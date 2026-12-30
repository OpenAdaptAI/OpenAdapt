"""Paired synthetic local observation trials. No desktop, network or model."""

from __future__ import annotations

import io
import json
import math
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from pathlib import Path

import psutil
from PIL import Image, ImageDraw

from openadapt_flow.remote_frame_contract import RemoteFrameContract
from openadapt_flow.vision.live import LiveObservation, Lost, Surface
from openadapt_flow.vision.match import find_template
from openadapt_flow.vision.settle import wait_settled_result

clock = time.monotonic
S = Surface(12, 3, 1, "fixture", "epoch", (0, 0, 320, 160), 1, (0, 0, 320, 160))
MASK = RemoteFrameContract(
    frame_width=320,
    frame_height=160,
    volatile_regions=((300, 0, 20, 20),),
    protected_regions=((0, 0, 290, 160),),
)
ICON = Image.new("RGB", (30, 24), "navy")
ImageDraw.Draw(ICON).polygon([(5, 3), (25, 12), (5, 21)], fill="white")


def png(image):
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def phase(image):
    return {0: "ready", 1: "loading", 2: "modal", 3: "ready", 4: "ready"}[
        image.getpixel((0, 0))[0]
    ]


class Fixture:
    """One unknown control location, then two pixel-only transitions."""

    binding = (12, 3, 1, S.bounds)

    def __init__(self, i):
        self.position = (30 + i * 23 % 180, 70)
        self.delay = 0.16 + 0.01 * (i % 6)
        self.screen = 0
        self.count = 0
        self.seen = set()
        self.condition = threading.Condition()
        self.closed = False
        self.next = 0
        self.due = 0
        self.fault = None
        self.target = S

    def action(self, location, destination):
        with self.condition:
            assert location == self.position and self.target == S
            assert self.screen == (0 if destination == 3 else 3)
            self.screen = 1
            self.due = clock() + (self.delay if destination == 3 else 0.035)
            self.destination = destination
            self.next = 0
            self.condition.notify_all()

    def render(self):
        now = clock()
        if self.due and now >= self.due:
            self.screen = self.destination
            self.due = 0
        self.count += 1
        self.seen.add(self.screen)
        image = Image.new(
            "RGB", S.size, ["gray", "blue", "red", "green", "white"][self.screen]
        )
        image.putpixel((0, 0), (self.screen, 0, 0))
        if self.screen in (0, 3):
            image.paste(ICON, self.position)
        if self.screen == 1:
            image.paste((int(now * 50) % 256, 0, 0), (300, 0, 320, 20))
        return image

    def screenshot(self):
        with self.condition:
            return png(self.render())

    def read(self):
        with self.condition:
            while self.next > clock() and not self.closed:
                self.condition.wait(max(0, self.next - clock()))
            if self.closed:
                raise Lost
            stamp = clock()
            image = self.render()
            self.next = min(stamp + 0.02, self.due) if self.due else stamp + 1
            seq = self.count
            return (
                seq - 2 if self.fault == "reorder" else seq,
                stamp - 2 if self.fault == "stale" else stamp,
                image,
            )

    def request_fresh(self):
        # A static synthetic screen still needs a real second sample for
        # stability. Do not fabricate a timestamp or reuse old pixels.
        with self.condition:
            self.next = min(self.next, clock() + 0.1)
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def stream(self):
        return LiveObservation(
            S, self, guard=lambda: self.target, classify=phase, contract=MASK
        ).start()


def verify(image, expected, position):
    if image.getpixel((0, 0))[0] != expected:
        raise AssertionError("wrong destination")
    if expected != 4:
        match = find_template(png(image), png(ICON))
        assert match and match.region == (*position, 30, 24)
        return match.region[:2]
    assert image.getpixel((100, 100)) == (255, 255, 255)


def trial(i, live, path):
    f = Fixture(i)
    db = sqlite3.connect(path)
    db.execute("create table if not exists state (value integer)")
    db.execute("delete from state")
    db.commit()
    cpu = time.process_time()
    start = clock()
    stream = f.stream() if live else None
    position = None
    redundant = 0
    last = None
    times = []
    try:
        for expected in (0, 3, 4):
            t = clock()
            if expected:
                f.action(position, expected)
            if expected == 4:
                db.execute("insert into state values (?)", (i,))
                db.commit()
            delivered_at = clock() if expected else start
            if stream:
                last = stream.wait(after=last, since=delivered_at, quiet=0.1)
                position = stream.inspect(
                    last, lambda image: verify(image, expected, f.position)
                )
            else:
                deadline = t + 1
                while True:
                    settled = wait_settled_result(f, timeout_s=1)
                    assert settled.settled and clock() < deadline
                    image = Image.open(io.BytesIO(settled.png))
                    if phase(image) != "loading":
                        break
                    redundant += 1
                position = verify(image, expected, f.position)
            if expected == 4:
                with sqlite3.connect(path) as reader:
                    assert reader.execute("select value from state").fetchall() == [
                        (i,)
                    ]
                reader.close()
            times.append((clock() - t) * 1000)
        elapsed = (clock() - start) * 1000
        retained = int(stream is not None and stream._pixels is not None)
    finally:
        db.close()
        if stream:
            stream.stop()
            assert stream._pixels is None
    return dict(
        discovery=times[0],
        navigation=times[1],
        replay=times[2],
        total=elapsed,
        captures=f.count,
        redundant_observations=redundant,
        model_calls=0,
        duplicates=f.count - len(f.seen),
        cpu=(time.process_time() - cpu) * 1000,
        rss_mib=psutil.Process().memory_info().rss / 2**20,
        retained=retained,
    )


def fault(name, live):
    # Same exact-target and ordering gate for baseline injected deliveries.
    f = Fixture(0)
    f.count = 2  # allow an older, still positive sequence number
    stream = f.stream() if live else None
    try:
        if stream:
            first = stream.wait()
        else:
            seq, stamp, _ = f.read()
        with f.condition:
            f.fault = name
            if name == "takeover":
                f.target = None
            elif name == "move":
                from dataclasses import replace

                f.target = replace(S, bounds=(1, 0, 320, 160))
            elif name == "modal":
                f.screen = 2
            f.next = 0
            f.condition.notify_all()
        if stream:
            return (
                "modal"
                if stream.wait(after=first, quiet=0.1).phase == "modal"
                else "miss"
            )
        n, t, image = f.read()
        if f.target != S or n <= seq or t <= stamp:
            return "stop"
        return "modal" if phase(image) == "modal" else "miss"
    except Lost:
        return "stop"
    except TimeoutError:
        return "timeout"
    finally:
        if stream:
            stream.stop()


def stats(values):
    return [
        round(statistics.median(values), 2),
        round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 2),
    ]


def run(n):
    results = {False: [], True: []}
    outcomes = {False: Counter(), True: Counter()}
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "synthetic.db"
        for i in range(-1, n):
            for live in (False, True) if i % 2 else (True, False):
                if i >= 0:
                    for name in ("stale", "reorder", "move", "takeover", "modal"):
                        outcomes[live][name + "_" + fault(name, live)] += 1
                try:
                    row = trial(i, live, path)
                except (Lost, TimeoutError, AssertionError) as exc:
                    print(f"trial={i} live={live}", file=sys.stderr)
                    traceback.print_exc()
                    if i >= 0:
                        outcomes[live][type(exc).__name__] += 1
                    continue
                if i < 0:
                    continue
                results[live].append(row)
    for live, rows in results.items():
        data = {k: stats([r[k] for r in rows]) for k in rows[0]} if rows else {}
        data["action"] = (
            stats([r[k] for r in rows for k in ("navigation", "replay")])
            if rows
            else []
        )
        print(
            json.dumps(
                dict(
                    live=live, success=len(rows), outcomes=outcomes[live], metrics=data
                )
            )
        )


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 40)
