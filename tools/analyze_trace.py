#!/usr/bin/env python3
"""Read a trace of perf_trace.py: how fast each call was, and how good.

    python3 tools/analyze_trace.py vimar_trace.jsonl [--call N] [--no-timeline]

For every call or view: the milliseconds, one event after the other; the way to
the first picture, sound and photo, split into our own code, ffmpeg, and waiting
for the panel, the cloud or the network; and what a person saw and heard, with a
verdict for the video, for hearing the street and for being heard there. A part
nobody used is "not tested", never "good".
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

CODE, FFMPEG, NET, PHONE = "Code/Python", "FFmpeg", "Cloud/Panel/Network", "Phone/person"

# Who we were waiting for until an event happened. The first match counts.
WAITED_FOR = [(re.compile(p), who) for p, who in (
    (r"sip\.(rx_|tcp_|tls_)", NET),
    (r"rtp\.(panel_|first_(sps|pps|idr)|sps)|encoder_\d+\.first_frame_fed", NET),
    (r"hub\.waited_", NET),
    (r"video\.(first_report_sent|begin)", CODE),
    (r"(encoder_\d+|grabber)\.(spawn|begin|stop|first_idr_fed|aud_flush)", CODE),
    (r"encoder_|grabber\.|ffmpeg", FFMPEG),
    (r"audio\.(encoder_listens|to_phone_first)", FFMPEG),
    (r"talk\.(decoder_ready|first_sound)", FFMPEG),
    (r"talk\.(from_phone|voice_heard)|homekit\.(setup|start|close)$|snapshot\.request", PHONE),
    (r"video\.(phone_report|keyframe_request|bitrate_request)", PHONE),
)]

# The ways through a call. The gaps between the stages of a way add up to its total.
SIP_OUT = r"sip\.(tx_invite|rx_\d+_invite|tx_ack)"
PATHS = [
    ("first picture on the phone", r"homekit\.(start|view_handed_over)", r"video\.to_phone_first",
     SIP_OUT + r"|hub\.(stream_opened|waited_\w+|settle)|rtp\.(media_ready|panel_video_first|first_idr)"
     r"|encoder_\d+\.(ready|begin|first_frame_fed|first_keyframe)|video\.(begin|switch_source)"),
    ("first street sound on the phone", r"homekit\.(start|view_handed_over)", r"audio\.to_phone_first",
     SIP_OUT + r"|hub\.(stream_opened|waited_\w+|settle)|rtp\.(media_ready|panel_audio_first)"
     r"|audio\.(tap_created|tap_attached|encoder_listens)"),
    ("ring to its photo", r"call\.incoming", r"encoder_\d+\.first_jpeg|grabber\.jpeg",
     r"rtp\.(setup_media|media_ready|panel_video_first|first_idr|sps|opening_reorder)|sip\.tx_18\d_invite"
     r"|encoder_\d+\.(spawn|ready|begin)|grabber\.(spawned|first_idr_fed|aud_flush)"),
    ("call to its photo", r"call\.outgoing", r"encoder_\d+\.first_jpeg|grabber\.jpeg",
     SIP_OUT + r"|rtp\.(setup_media|media_ready|panel_video_first|first_idr|sps|opening_reorder)"
     r"|encoder_\d+\.(ready|begin)|grabber\.(spawned|first_idr_fed|aud_flush)"),
    ("answer to the call being up", r"call\.answer", r"call\.connected", r"sip\.tx_200_invite|rtp\.enable_tx"),
    ("first word to the panel", r"talk\.from_phone_first", r"rtp\.first_voice_to_panel",
     r"talk\.(decoder_ready|first_sound|voice_heard|held_voice_sent)|call\.(answer|connected)"
     r"|sip\.tx_200_invite|rtp\.enable_tx"),
    ("hang-up", r"call\.hangup$", r"call\.idle", r"sip\.tx_bye"),
]

GOOD, FAIR, POOR, NONE = "good", "fair", "POOR", "not tested"
RANK = {GOOD: 0, FAIR: 1, POOR: 2}


class Event:
    def __init__(self, raw: dict) -> None:
        self.ms: float = raw["ts_mono_ms"]
        self.call: int = raw["call_seq"]
        self.view: int = raw["session_id"]
        self.layer: str = raw["layer"]
        self.name = f"{raw['layer']}.{raw['event']}"
        self.meta: dict[str, float] = raw["meta"]


def load(path: Path) -> list[Event]:
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(Event(json.loads(line)))
        except (ValueError, KeyError, TypeError):
            continue            # the last line of a trace copied while it was written
    return sorted(events, key=lambda e: e.ms)


def waited_for(name: str) -> str:
    return next((who for pattern, who in WAITED_FOR if pattern.search(name)), CODE)


def of_view(events: list[Event], view: int) -> list[Event]:
    """What concerns one view: its own events and the call's."""
    return [e for e in events if e.view in (0, view)]


def walk(events: list[Event], start: str, target: str, stages: str) -> list[Event]:
    """The stages of a way, first to last, or [] when it was not walked."""
    first = next((e for e in events if re.fullmatch(start, e.name)), None)
    last = first and next((e for e in events if e.ms >= first.ms and re.fullmatch(target, e.name)), None)
    if not last:
        return []
    between = [e for e in events if first.ms <= e.ms <= last.ms and e not in (first, last)
               and re.fullmatch(stages, e.name)]
    return [first, *between, last]


def ways(events: list[Event]) -> list[tuple[str, int, list[Event]]]:
    found = []
    views = sorted({e.view for e in events if e.view}) or [0]
    for title, start, target, stages in PATHS:
        for view in views if start.startswith(("homekit", "talk")) else [0]:
            way = walk(of_view(events, view), start, target, stages)
            if way:
                found.append((title, view, way))
    return found


# ─── quality ─────────────────────────────────────────────────────────────────

def last(events: list[Event], name: str) -> dict[str, float]:
    """The totals of a metric, or its latest interim report when the call was cut.

    Ignores interim _stats emitted after ``homekit.view_held`` (old traces where
    hold-period silence fill kept flushing after the call ended)."""
    held_at = next((e.ms for e in events if e.name == "homekit.view_held"), None)
    for suffix in ("_total", "_stats", ""):
        for e in reversed(events):
            if e.name == name + suffix:
                if suffix == "_stats" and held_at is not None and e.ms > held_at:
                    continue
                return e.meta
    return {}


def share(part: float, whole: float) -> float:
    return 100 * part / whole if whole > 0 else 0.0


def check(what: str, value: float | None, good: float, fair: float, unit: str, note: str = ""):
    """(verdict, text), lower is better; None when there is nothing to judge."""
    if value is None:
        return None
    verdict = GOOD if value <= good else FAIR if value <= fair else POOR
    return verdict, f"{what}: {value:.4g} {unit}{f' ({note})' if note else ''}"


def verdict_of(checks: list) -> str:
    real = [c[0] for c in checks if c and c[0] in RANK]
    return max(real, key=RANK.__getitem__) if real else NONE


def phone_loss(events: list[Event], layer: str, packets: float) -> tuple[float | None, dict[str, float]]:
    reports = [e.meta for e in events if e.name == f"{layer}.phone_report"]
    if not reports:
        return None, {}
    rtts = sorted(r["rtt_ms"] for r in reports if "rtt_ms" in r)
    worst = {"jitter": max(r["jitter_ms"] for r in reports)}
    if rtts:
        worst["rtt"] = rtts[len(rtts) // 2]
    return share(max(0.0, reports[-1]["lost_total"]), packets), worst


def video_quality(events: list[Event]) -> list:
    panel, sent = last(events, "rtp.panel_video"), last(events, "video.to_phone")
    seen = sent or panel
    if not seen.get("frames"):
        return []
    elapsed = seen["elapsed_ms"]
    repair = last(events, "rtp.video_repair_ms")
    lost, net = phone_loss(events, "video", sent.get("packets", 0))
    panel_freeze = panel.get("freeze_ms", 0.0)
    if sent and panel and panel_freeze > 0:
        added_ms = max(0.0, sent["freeze_ms"] - panel_freeze)
        freeze_checks = [
            check("picture standing still (added here)", share(added_ms, elapsed), 1, 5, "% of the time",
                  f"added {added_ms:.0f} ms on top of {panel_freeze:.0f} ms from panel/cloud; "
                  f"total {sent['freeze_ms']:.0f} ms, {sent['freezes']:.0f} freezes"),
            check("picture standing still (panel, cloud)", share(panel_freeze, panel["elapsed_ms"]), 1, 5,
                  "% of the time", f"{panel.get('freezes', 0):.0f} freezes, {panel_freeze:.0f} ms"),
        ]
    else:
        freeze_checks = [
            check("picture standing still", share(seen["freeze_ms"], elapsed), 1, 5, "% of the time",
                  f"{seen['freezes']:.0f} freezes, {seen['freeze_ms']:.0f} ms"),
        ]
    checks = [
        *freeze_checks,
        check("longest gap between two frames", seen.get("interval_ms_max"), 300, 1000, "ms"),
        check("picture damaged by lost packets", share(repair.get("sum", 0), panel.get("elapsed_ms", 0)),
              2, 10, "% of the time", f"{repair.get('n', 0):.0f} times"),
        check("lost before us (panel, cloud)", share(panel.get("missing", 0), panel.get("packets", 0)), 0.5, 3, "%"),
        check("lost after us (to the phone or home hub)", lost, 1, 4, "%"),
        check("buffering the phone needs", seen.get("buffer_ms_p95"), 150, 400, "ms (p95)"),
        ("info", f"{seen['fps']:.1f} frames/s at {seen['kbps']:.0f} kbit/s, usual gap "
                 f"{seen.get('interval_ms_p50', 0):.0f} ms; the panel sends {panel.get('fps', 0):.1f} frames/s "
                 f"at {panel.get('kbps', 0):.0f} kbit/s"),
    ]
    if net:
        checks.append(("info", f"network to the phone or home hub: round trip {net.get('rtt', 0):.0f} ms, "
                               f"jitter up to {net['jitter']:.0f} ms"))
    asked = sum(e.name == "video.keyframe_request" for e in events)
    if asked:
        checks.append((FAIR, f"the phone lost the picture and asked for a new one {asked} times"))
    return checks


def loudness(level: dict[str, float], who: str) -> tuple | None:
    if not level.get("blocks"):
        return None
    text = (f"{who}: {share(level['heard'], level['blocks']):.0f}% of the time above the noise, "
            f"loud parts at {level['dbfs_p95']:.0f} dBFS")
    if level["clipped"] > level["blocks"] * 0.02:
        return FAIR, text + ", distorted (clipping)"
    return ("info" if level["heard"] else NONE), text + ("" if level["heard"] else ": nobody spoke, or it is silent")


def hearing_quality(events: list[Event]) -> list:
    panel, sent = last(events, "rtp.panel_audio"), last(events, "audio.to_phone")
    seen = sent or panel
    if not seen.get("packets"):
        return []
    lost, net = phone_loss(events, "audio", sent.get("packets", 0))
    encode = last(events, "audio.encode")
    checks = [
        check("sound missing", share(seen.get("short_ms", 0), seen["elapsed_ms"]), 1, 4, "% of the time",
              f"{seen.get('short_ms', 0):.0f} ms"),
        check("longest silence between two packets", seen["gap_max_ms"] - seen.get("ptime_ms", 0), 80, 250, "ms"),
        check("lost before us (panel, cloud)", share(panel.get("missing", 0), panel.get("packets", 0)), 0.5, 3, "%",
              f"{panel.get('reordered', 0):.0f} out of order"),
        check("lost after us (to the phone or home hub)", lost, 1, 4, "%"),
        check("buffering the phone needs", seen.get("buffer_ms_p95"), 60, 200, "ms (p95)"),
        check("delay added here, packet in to packet out", encode.get("ms_p50"), 80, 160, "ms",
              f"p95 {encode.get('ms_p95', 0):.0f} ms, packets of {seen.get('ptime_ms', 0):.0f} ms"),
        loudness(last(events, "rtp.panel_sound"), "the street"),
    ]
    if net:
        checks.append(("info", f"network to the phone or home hub: round trip {net.get('rtt', 0):.0f} ms, "
                               f"jitter up to {net['jitter']:.0f} ms"))
    return checks


def talking_quality(events: list[Event]) -> list:
    phone, pacer = last(events, "talk.from_phone"), last(events, "rtp.voice_pacer")
    if not phone.get("packets"):
        return []
    if not pacer.get("voice_ms"):
        return [(POOR, "the phone sent a voice, nothing of it left for the panel")]
    decode = last(events, "talk.decode_ms")
    delay = decode.get("p50", 0) + pacer["queue_ms_p50"]
    dropped = last(events, "rtp.voice_dropped_ms").get("total", 0)
    echo = last(events, "rtp.echo")
    checks = [
        check("holes in the voice to the panel", share(pacer["hole_ms"], pacer["voice_ms"]), 1, 4, "% of the speech",
              f"{pacer['holes']:.0f} holes, {pacer['hole_ms']:.0f} ms"),
        check("voice thrown away, queue full", share(dropped, pacer["voice_ms"]), 1, 4, "%", f"{dropped:.0f} ms"),
        check("lost between the phone and us", share(phone["missing"], phone["packets"]), 1, 4, "%",
              f"{phone['reordered']:.0f} out of order"),
        check("delay added here", delay, 100, 200, "ms",
              f"decoder {decode.get('p50', 0):.0f} + queue {pacer['queue_ms_p50']:.0f}, "
              f"queue p95 {pacer['queue_ms_p95']:.0f}"),
        check("unevenness of the phone's packets", phone.get("buffer_ms_p95"), 60, 200, "ms (p95)",
              f"packets of {phone.get('ptime_ms', 0):.0f} ms"),
        loudness(last(events, "rtp.voice_sent"), "the voice to the panel"),
    ]
    if echo.get("lag_ms"):
        checks.append(("info", f"our voice comes back from the panel's microphone after {echo['lag_ms']:.0f} ms "
                               f"(match {echo['match']:.2f}): cloud and panel, both ways"))
    return checks


def sync_quality(events: list[Event]) -> list:
    """Sound against picture, as far as this end adds to it."""
    encoders = [e.meta for e in events if re.fullmatch(r"encoder_\d+\.stop", e.name) and "frame_delay_ms_p50" in e.meta]
    encode = last(events, "audio.encode")
    if not encoders or "ms_p50" not in encode:
        return []
    video = max(encoders, key=lambda m: m["packets_out"])["frame_delay_ms_p50"]
    apart = encode["ms_p50"] - video
    return [check("sound behind the picture" if apart >= 0 else "picture behind the sound",
                  abs(apart), 80, 160, "ms", f"re-encoding {video:.0f} ms, sound {encode['ms_p50']:.0f} ms")]


ASPECTS = [("Video", video_quality), ("Hearing the street", hearing_quality),
           ("Being heard at the panel", talking_quality), ("Sound and picture together", sync_quality)]


# ─── report ──────────────────────────────────────────────────────────────────

def meta_text(meta: dict[str, float]) -> str:
    return " ".join(f"{k}={v:g}" for k, v in meta.items())


def kind_of(events: list[Event]) -> str:
    names = {e.name for e in events}
    kind = "ring" if "call.incoming" in names else "view" if "call.outgoing" in names else "no call"
    if kind == "ring":
        kind += ", answered" if "call.connected" in names else ", not answered"
    return kind


def call_views(events: list[Event]) -> list[int]:
    """Views that started or were handed over during this call."""
    return sorted({e.view for e in events if e.name in ("homekit.start", "homekit.view_handed_over")})


def view_kind(events: list[Event], view: int, starts: dict[int, dict[str, float]] | None = None) -> str:
    """A home hub relaying for a phone away from home asks for 60 ms packets."""
    start = next((e.meta for e in events if e.view == view and e.name == "homekit.start"),
                 (starts or {}).get(view, {}))
    handed = any(e.view == view and e.name == "homekit.view_handed_over" for e in events)
    if not start and handed:
        return f"view {view}: handed over"
    where = "away (home hub)" if start.get("ptime_ms", 0) >= 40 else "at home"
    tag = ", handed over" if handed else ""
    return (f"view {view}: {where}{tag}, {start.get('width', 0):.0f}x{start.get('height', 0):.0f}"
            f"@{start.get('fps', 0):.0f}, {start.get('kbps', 0):.0f} kbit/s, {start.get('ptime_ms', 0):.0f} ms packets")


def print_timeline(events: list[Event]) -> None:
    print(f"\n  {'+ms':>9} {'Δms':>8}  {'waited for':<20} event")
    previous = zero = events[0].ms
    for e in events:
        if e.name.endswith(("_stats", "_total", ".phone_report")):
            continue
        who = f" [view {e.view}]" if e.view else ""
        print(f"  {e.ms - zero:9.1f} {e.ms - previous:8.1f}  {waited_for(e.name):<20} {e.name}{who}"
              f"{'  ' + meta_text(e.meta) if e.meta else ''}")
        previous = e.ms


def print_ways(found: list[tuple[str, int, list[Event]]]) -> None:
    for title, view, way in found:
        spent: dict[str, float] = defaultdict(float)
        print(f"\n  {title}{f' (view {view})' if view else ''}: {way[-1].ms - way[0].ms:.0f} ms")
        for before, e in zip(way, way[1:], strict=False):
            gap = e.ms - before.ms
            spent[waited_for(e.name)] += gap
            print(f"    {gap:8.1f}  {waited_for(e.name):<20} {before.name} → {e.name}")
        print("    " + ", ".join(f"{who} {ms:.0f} ms" for who, ms in sorted(spent.items(), key=lambda x: -x[1])))


def quality(events: list[Event]) -> list[tuple[str, int, str, list]]:
    """(aspect, view, verdict, checks) for every view, or for the call without one."""
    out = []
    for view in call_views(events) or [0]:
        mine = of_view(events, view)
        for title, judge in ASPECTS:
            checks = [c for c in judge(mine) if c]
            out.append((title, view, verdict_of(checks), checks))
    return out


def print_quality(judged: list[tuple[str, int, str, list]]) -> None:
    print("\n  Quality")
    for title, view, verdict, checks in judged:
        print(f"    {title}{f' (view {view})' if view else ''}: {verdict}")
        for mark, text in checks:
            print(f"      {'' if mark == 'info' else mark:<10} {text}")


def print_resources(events: list[Event]) -> None:
    rows = [f"{e.layer} {e.meta['cpu_ms']:.0f} ms" for e in events if e.meta.get("cpu_ms")]
    rows += [f"sound encoder {e.meta['audio_cpu_ms']:.0f} ms" for e in events if e.meta.get("audio_cpu_ms")]
    if rows:
        print("\n  ffmpeg CPU: " + ", ".join(rows))
    lag = last(events, "rtp.loop_lag_ms")
    if lag:
        print(f"  event loop late by {lag['p50']:.1f} ms (p50), {lag['p95']:.1f} (p95), {lag['max']:.1f} (max)")
    patched = [f"{e.layer} {e.name.rsplit('.', 1)[1].removesuffix('_total')} {e.meta['total']:.0f}"
               for e in events if e.layer.startswith("ffmpeg") and "total" in e.meta]
    if patched:
        print("  ffmpeg messages: " + ", ".join(patched))


def summary(calls: dict[int, list[Event]], starts: dict[int, dict[str, float]] | None = None) -> None:
    print(f"\n{'call':>4}  {'what':<20} {'view':<8} {'picture':>8} {'sound':>8} {'photo':>8}  "
          f"{'video':<11}{'hearing':<11}{'talking':<11}")
    for seq, events in calls.items():
        times = {(title, view): f"{way[-1].ms - way[0].ms:.0f}" for title, view, way in ways(events)}
        photo = times.get(("ring to its photo", 0)) or times.get(("call to its photo", 0)) or "-"
        verdicts = defaultdict(dict)
        for title, view, verdict, _ in quality(events):
            verdicts[view][title] = verdict
        for view, v in verdicts.items():
            kind = view_kind(events, view, starts) if view else ""
            where = ("-" if not view else "away" if "away" in kind else "home" if "at home" in kind else "handed")
            print(f"{seq:>4}  {kind_of(events):<20} {where:<8} "
                  f"{times.get((PATHS[0][0], view), '-'):>8} {times.get((PATHS[1][0], view), '-'):>8} {photo:>8}  "
                  + "".join(f"{v[title]:<11}" for title, _ in ASPECTS[:3]))
    print("\n(ms; good/fair/POOR as measured here: what the person said they saw and heard comes first)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("trace", type=Path)
    parser.add_argument("--call", type=int, help="only this call")
    parser.add_argument("--no-timeline", action="store_true", help="leave the event list out")
    args = parser.parse_args(argv)
    try:
        events = load(args.trace)
    except OSError as err:
        print(f"{args.trace}: {err.strerror}", file=sys.stderr)
        return 2
    starts = {e.view: e.meta for e in events if e.name == "homekit.start"}
    calls: dict[int, list[Event]] = defaultdict(list)
    for e in events:
        if args.call is None or e.call == args.call:
            calls[e.call].append(e)
    calls = dict(sorted(calls.items()))
    idle = calls.pop(0, [])
    if not calls and not idle:
        print("No events in this trace", file=sys.stderr)
        return 1
    for seq, mine in calls.items():
        print(f"\n{'═' * 78}\nCall {seq}: {kind_of(mine)}, {(mine[-1].ms - mine[0].ms) / 1000:.1f} s")
        for view in call_views(mine):
            print("  " + view_kind(mine, view, starts))
        if not args.no_timeline:
            print_timeline(mine)
        print_ways(ways(mine))
        print_quality(quality(mine))
        print_resources(mine)
    if idle and not args.no_timeline:
        print(f"\n{'═' * 78}\nOutside the calls (connection, registration, Home tile)")
        print_timeline(idle)
    if calls:
        summary(calls, starts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
