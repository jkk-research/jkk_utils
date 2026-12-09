#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mcap_to_mat.py — ROS 2 MCAP -> MATLAB .mat converter (no ROS 2 installation needed)

Install:
    pip install mcap mcap-ros2-support numpy scipy

Usage:
    python3 mcap_to_mat.py can_varosi_2026-11-18_14-52_kicsi2.mcap
    python3 mcap_to_mat.py <bag>.mcap -o out.mat --include nissan9/battery --include nissan9/gps/nova/odom
    python3 mcap_to_mat.py <bag>.mcap --exclude oem7raw --exclude fixposition/nmea

Output (default: <bag>.mat, MATLAB v5 format, compressed):
    Every topic becomes a separate MATLAB variable, named after the topic:
        /nissan9/gps/nova/odom  ->  nissan9_gps_nova_odom
    Each variable is a struct mirroring the ROS message layout; every field is a column vector (N×1):
        nissan9_gps_nova_odom.t                       % log time [s, UNIX epoch]
        nissan9_gps_nova_odom.t_rel                   % log time since bag start [s]
        nissan9_gps_nova_odom.t_stamp                 % header.stamp [s] (if the message has a header)
        nissan9_gps_nova_odom.pose.pose.position.x    % N×1 double
        nissan9_gps_nova_odom.pose.covariance         % N×36 double (fixed-length array -> matrix)
        nissan9_gps_nova_odom.header.frame_id         % N×1 cell (strings)
    Variable-length array -> N×1 cell; bytes -> N×1 cell of uint8 vectors.
    List of messages (e.g. /tf transforms) -> sub-struct with one row per element, plus
        msg_idx: index (1-based) of the message the element belongs to.
    Integers are stored as double (except values beyond 2^53: those stay int64/uint64).
    The `mcap_info` variable: source file, start time, topic <-> variable name <-> type <-> message count.

In MATLAB:
    load('can_varosi_2026-11-18_14-52_kicsi2.mat')            % everything
    S = load('bag.mat', 'nissan9_gps_nova_odom');             % a single topic
    o = S.nissan9_gps_nova_odom; plot(o.pose.pose.position.x, o.pose.pose.position.y)

Image topics (sensor_msgs/Image, CompressedImage) are skipped.
"""
import argparse
import hashlib
import re
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from scipy.io import savemat

SKIP_TYPES_DEFAULT = (
    "sensor_msgs/msg/Image",
    "sensor_msgs/msg/CompressedImage",
)
MAX_EXACT_INT = 2 ** 53
META_KEYS = ("t", "t_rel", "t_stamp")


# --------------------------------------------------------------------------
# Column-wise collection
# --------------------------------------------------------------------------
class Table:
    """Collects the fields of a topic (or of a message list) column by column."""

    def __init__(self):
        self.n = 0
        self.cols = {}  # field name -> Column, or Nested (embedded message)

    def add(self, msg):
        self._add_obj(self, msg, self.n)
        self.n += 1

    @staticmethod
    def _add_obj(table, obj, row):
        for name in type(obj).__slots__ if hasattr(type(obj), "__slots__") else vars(obj):
            v = getattr(obj, name)
            if isinstance(v, SimpleNamespace):
                sub = table.cols.get(name)
                if sub is None:
                    sub = table.cols[name] = Nested()
                Table._add_obj(sub, v, row)
            else:
                col = table.cols.get(name)
                if col is None:
                    col = table.cols[name] = Column()
                col.append(v, row)


class Nested:
    """Embedded (non-list) message: same number of rows as its parent."""

    def __init__(self):
        self.cols = {}


class Column:
    def __init__(self):
        self.values = []      # scalar / string / primitive list per row
        self.sub = None       # Table, if this is a message list
        self.sub_idx = []     # for message-list elements: parent row index (0-based)

    def append(self, v, row):
        if isinstance(v, (list, tuple)) and v and isinstance(v[0], SimpleNamespace):
            if self.sub is None:
                self.sub = Table()
            for e in v:
                self.sub.add(e)
                self.sub_idx.append(row)
            self.values.append(None)
        elif isinstance(v, (bytes, bytearray)):
            self.values.append(np.frombuffer(bytes(v), dtype=np.uint8))
        elif isinstance(v, np.ndarray):
            self.values.append(v)
        elif isinstance(v, tuple):
            self.values.append(list(v))
        else:
            self.values.append(v)


# --------------------------------------------------------------------------
# Conversion to numpy / MATLAB-compatible structures
# --------------------------------------------------------------------------
def _cell(items):
    out = np.empty((len(items), 1), dtype=object)
    for i, it in enumerate(items):
        out[i, 0] = it
    return out


def _numeric(vals):
    a = np.asarray(vals)
    if a.dtype == bool:
        return a.reshape(-1, 1)
    if np.issubdtype(a.dtype, np.integer):
        if a.size and (a.max() >= MAX_EXACT_INT or a.min() <= -MAX_EXACT_INT):
            return a.reshape(-1, 1)
        return a.astype(np.float64).reshape(-1, 1)
    return a.astype(np.float64).reshape(-1, 1)


def finalize_column(col):
    if col.sub is not None:
        d = finalize_table(col.sub)
        d["msg_idx"] = (np.asarray(col.sub_idx, dtype=np.float64) + 1).reshape(-1, 1)
        return d
    vals = col.values
    if not vals:
        return np.zeros((0, 1))
    if all(isinstance(v, str) for v in vals):
        return _cell(vals)
    if all(isinstance(v, (bool, int, float, np.number)) for v in vals):
        return _numeric(vals)
    if all(isinstance(v, (list, np.ndarray)) or v is None for v in vals):
        seqs = [np.asarray(v if v is not None else []) for v in vals]
        lens = {len(s) for s in seqs}
        if len(lens) == 1 and lens != {0} and all(s.dtype != object and s.dtype.kind != "U" for s in seqs):
            m = np.vstack(seqs)
            if m.dtype == np.uint8:
                return m
            return m.astype(np.float64) if m.dtype.kind in "iuf" else m
        if all(s.dtype.kind in "U" for s in seqs if len(s)):
            return _cell([_cell(list(s)) for s in seqs])
        return _cell([s.astype(np.float64) if s.dtype.kind in "iuf" and s.dtype != np.uint8 else s
                      for s in seqs])
    return _cell([str(v) for v in vals])  # mixed types: store as strings


def finalize_table(t):
    out = {}
    for name, c in t.cols.items():
        v = finalize_table(c) if isinstance(c, Nested) else finalize_column(c)
        if isinstance(v, dict) and not v:
            continue  # message with constants only (e.g. NmeaConsts): no fields
        out[name] = v
    return out


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------
def var_name(topic, used):
    name = re.sub(r"[^0-9A-Za-z_]", "_", topic.strip("/"))
    name = re.sub(r"_+", "_", name).strip("_") or "topic"
    if not name[0].isalpha():
        name = "t_" + name
    if len(name) > 63:
        h = hashlib.md5(topic.encode()).hexdigest()[:6]
        name = name[:56] + "_" + h
    base, i = name, 2
    while name in used:
        suffix = f"_{i}"
        name = base[:63 - len(suffix)] + suffix
        i += 1
    used.add(name)
    return name


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def convert(path, out, include, exclude, skip_types, compress):
    from mcap.reader import make_reader
    from mcap_ros2.decoder import DecoderFactory

    with open(path, "rb") as fh:
        reader = make_reader(fh, decoder_factories=[DecoderFactory()])
        summary = reader.get_summary()
        stats = summary.statistics
        counts = stats.channel_message_counts if stats else {}
        start_ns = stats.message_start_time if stats else None

        topics, types = [], {}
        for cid, ch in summary.channels.items():
            typ = summary.schemas[ch.schema_id].name if ch.schema_id in summary.schemas else "?"
            types[ch.topic] = typ
            if counts and counts.get(cid, 0) == 0:
                continue
            if typ in skip_types:
                print(f"  skipped (type): {ch.topic} [{typ}]")
                continue
            if include and not any(re.search(p, ch.topic) for p in include):
                continue
            if any(re.search(p, ch.topic) for p in exclude):
                print(f"  skipped (exclude): {ch.topic}")
                continue
            topics.append(ch.topic)
        topics = sorted(set(topics))
        if not topics:
            raise SystemExit("No topics to convert.")
        total = sum(n for cid, n in counts.items() if summary.channels[cid].topic in topics) if counts else 0
        print(f"Reading {len(topics)} topics, {total} messages: {path}")

        tables = {t: Table() for t in topics}
        tlog = {t: [] for t in topics}
        tstamp = {t: [] for t in topics}
        failed = {}
        n, t0 = 0, time.time()
        for _s, ch, m, msg in reader.iter_decoded_messages(topics=topics):
            topic = ch.topic
            try:
                tables[topic].add(msg)
            except Exception as e:  # noqa: BLE001
                failed.setdefault(topic, repr(e))
                continue
            tlog[topic].append(m.log_time)
            h = getattr(msg, "header", None)
            st = getattr(h, "stamp", None)
            tstamp[topic].append(st.sec + st.nanosec * 1e-9 if st is not None else np.nan)
            n += 1
            if n % 200000 == 0:
                pct = f" ({100 * n / total:.0f}%)" if total else ""
                print(f"  {n} messages{pct}, {time.time() - t0:.0f} s", flush=True)
        if start_ns is None:
            start_ns = min((v[0] for v in tlog.values() if v), default=0)

    print("Converting to MATLAB structs...")
    used = {"mcap_info"}
    mdict, info_rows = {}, []
    for topic in topics:
        tab = tables[topic]
        if tab.n == 0:
            continue
        d = finalize_table(tab)
        lt = np.asarray(tlog[topic], dtype=np.int64)
        meta = {
            "t": (lt * 1e-9).reshape(-1, 1),
            "t_rel": ((lt - start_ns) * 1e-9).reshape(-1, 1),
        }
        ts = np.asarray(tstamp[topic], dtype=np.float64)
        if np.isfinite(ts).any():
            meta["t_stamp"] = ts.reshape(-1, 1)
        for k, v in meta.items():
            d[k if k not in d else k + "_mcap"] = v
        vn = var_name(topic, used)
        mdict[vn] = d
        info_rows.append((topic, vn, types.get(topic, "?"), float(tab.n)))

    mdict["mcap_info"] = {
        "source_file": Path(path).name,
        "start_time": float(start_ns) * 1e-9,
        "topic": _cell([r[0] for r in info_rows]),
        "variable": _cell([r[1] for r in info_rows]),
        "type": _cell([r[2] for r in info_rows]),
        "count": np.array([r[3] for r in info_rows]).reshape(-1, 1),
    }
    print(f"Saving: {out}")
    savemat(out, mdict, do_compression=compress, long_field_names=True, oned_as="column")

    w = max(len(r[1]) for r in info_rows)
    for topic, vn, typ, cnt in info_rows:
        print(f"  {vn:<{w}}  {int(cnt):>8}  {typ}")
    for topic, err in failed.items():
        print(f"  ERROR, skipped: {topic}: {err}")
    print(f"Done: {out}  ({len(info_rows)} variables, {Path(out).stat().st_size / 1e6:.1f} MB, "
          f"{time.time() - t0:.0f} s)")


def main():
    ap = argparse.ArgumentParser(description="ROS 2 MCAP -> MATLAB .mat converter")
    ap.add_argument("mcap")
    ap.add_argument("-o", "--out", default=None, help="output .mat file (default: <bag>.mat)")
    ap.add_argument("--include", action="append", default=[], metavar="REGEX",
                    help="only topics matching REGEX (repeatable)")
    ap.add_argument("--exclude", action="append", default=[], metavar="REGEX",
                    help="skip topics matching REGEX (repeatable)")
    ap.add_argument("--skip-type", action="append", default=list(SKIP_TYPES_DEFAULT), metavar="TYPE",
                    help="message type to skip (default: Image, CompressedImage)")
    ap.add_argument("--no-compress", action="store_true", help="no compression (faster saving)")
    a = ap.parse_args()
    out = a.out or str(Path(a.mcap).with_suffix(".mat"))
    convert(a.mcap, out, a.include, a.exclude, set(a.skip_type), not a.no_compress)


if __name__ == "__main__":
    main()
