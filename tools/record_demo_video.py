"""Record a walkthrough of the app as a video, by actually using it.

    python tools/record_demo_video.py

Drives a real browser through the demo and records what happens. Nothing here
is staged: the figures on screen are the ones the pipeline produced, and if
the app broke the recording would show it breaking. A screencast assembled
from mock-ups would be easier and would be worth nothing.

The pacing is deliberate. A demo video is watched once, usually muted, often
at a glance - so each screen holds long enough to read, the cursor moves at a
speed a human eye can follow, and nothing important happens during a scroll.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist" / "video"

#: 720p. Large enough to read a table, small enough to upload anywhere.
SIZE = {"width": 1280, "height": 720}


def _ffmpeg() -> "str | None":
    """ffmpeg from PATH, or the copy Playwright ships with."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in sorted(
        Path.home().glob("AppData/Local/ms-playwright/ffmpeg-*/ffmpeg-win64.exe")
    ):
        return str(candidate)
    return None


def record(url: str, target: Path) -> Path:
    from playwright.sync_api import expect, sync_playwright

    expect.set_options(timeout=30_000)
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    with sync_playwright() as driver:
        # Headed, with a window deliberately larger than the frame.
        #
        # Two failure modes were traded off here. Headless composites nothing
        # while a page sits still, so the opening seconds - a static landing
        # page - recorded as blank white. Headed composites continuously, but
        # its default window is smaller than a 1280x720 viewport, which
        # letterboxes the frame in grey. Oversizing the window fixes the
        # second without reintroducing the first.
        browser = driver.chromium.launch(
            headless=False,
            args=[f"--window-size={SIZE['width'] + 160},{SIZE['height'] + 200}"],
        )
        context = browser.new_context(
            viewport=SIZE,
            record_video_dir=str(OUT),
            record_video_size=SIZE,
            device_scale_factor=2,
        )
        page = context.new_page()

        def beat(seconds: float = 1.6) -> None:
            """Long enough to read the thing that just appeared."""
            page.wait_for_timeout(int(seconds * 1000))

        def creep(selector: str) -> None:
            """Move to an element the way a hand does, not the way code does."""
            box = page.locator(selector).first.bounding_box()
            page.mouse.move(
                box["x"] + box["width"] / 2,
                box["y"] + box["height"] / 2,
                steps=25,
            )
            page.wait_for_timeout(400)

        print("  opening", url)
        page.goto(url, wait_until="networkidle")
        expect(page.locator(".sample").first).to_be_visible()

        # A frame is only recorded when something changes, so hold the opening
        # shot with a slow drift rather than a sleep - otherwise the first
        # seconds of the video are whatever was on screen before the page was.
        for x in range(0, 700, 40):
            page.mouse.move(200 + x * 0.4, 300 + x * 0.1)
            page.wait_for_timeout(90)

        print("  loading the sample")
        creep(".sample")
        page.locator(".sample").first.click()
        expect(page.locator("#view-columns")).to_be_visible()
        beat(2.6)

        print("  the confirm-columns step")
        # The point of this screen is that a person sees it, so it gets time.
        page.mouse.wheel(0, 260)
        beat(2.4)
        declined = page.locator(".map-row", has_text="Supplier Name")
        if declined.count():
            declined.first.scroll_into_view_if_needed()
            creep(".map-row:has-text('Supplier Name')")
            beat(3.0)  # "not mapped", with its reason
        page.mouse.wheel(0, 400)
        beat(1.6)

        print("  reconciling")
        page.locator("#run-reconcile").scroll_into_view_if_needed()
        creep("#run-reconcile")
        page.locator("#run-reconcile").click()
        expect(page.locator("#view-results")).to_be_visible()
        expect(page.locator("#loading")).to_be_hidden()
        beat(3.0)  # the tiles

        for label, dwell, scroll in (
            ("Do this next", 3.0, 0),
            ("Exceptions", 3.4, 320),
            ("Supplier revisions", 3.2, 0),
            ("Matches", 2.8, 260),
            ("Suppliers", 2.4, 0),
        ):
            tab = page.locator("#tabs .tab", has_text=label)
            if not tab.count():
                continue
            print(f"  tab: {label}")
            creep(f"#tabs .tab:has-text('{label}')")
            tab.first.click()
            page.wait_for_timeout(500)
            if scroll:
                page.mouse.wheel(0, scroll)
            beat(dwell)
            page.mouse.wheel(0, -900)
            page.wait_for_timeout(300)

        page.mouse.wheel(0, -2000)
        beat(2.4)  # land back on the tiles, so the last frame is the headline

        context.close()  # the video is only written on close
        browser.close()

    produced = sorted(OUT.glob("*.webm"))
    if not produced:
        raise SystemExit("playwright wrote no video")
    raw = produced[0]
    raw.rename(target.with_suffix(".webm"))
    return target.with_suffix(".webm")


#: Dropped from the front of every recording. A headed browser spends its
#: first moment sizing its window, and those frames are grey padding rather
#: than the page - the worst possible opening for a video most people judge
#: in two seconds.
TRIM_LEAD_SECONDS = 1.5


def to_mp4(source: Path, target: Path) -> "Path | None":
    """H.264, which is what every social platform actually wants."""
    binary = _ffmpeg()
    if binary is None:
        print("  ffmpeg not found; leaving the .webm as it is")
        return None
    result = subprocess.run(
        [
            binary, "-y",
            "-ss", str(TRIM_LEAD_SECONDS),
            "-i", str(source),
            "-c:v", "libx264",
            "-preset", "slow",
            "-crf", "20",
            # Chromium records at a variable frame rate; social players want a
            # constant one, and yuv420p is the pixel format they all decode.
            "-r", "30",
            "-pix_fmt", "yuv420p",
            # Dimensions must be even for H.264.
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-movflags", "+faststart",
            "-an",
            str(target),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stderr[-800:], file=sys.stderr)
        return None
    return target


#: Where the poster frame is taken from. Chosen deliberately: the results
#: are on screen, the loading overlay has gone, and the headline figure is
#: the first thing a still frame shows. Earlier moments catch the spinner
#: mid-fade; later ones land on a dense table that reads as noise at
#: thumbnail size.
POSTER_AT_SECONDS = 19


def write_poster(source: Path, target: Path) -> "Path | None":
    """A still for the video to show before anyone presses play."""
    binary = _ffmpeg()
    if binary is None:
        return None
    result = subprocess.run(
        [binary, "-y", "-loglevel", "error",
         "-ss", str(POSTER_AT_SECONDS), "-i", str(source),
         "-frames:v", "1", "-q:v", "3", str(target)],
        capture_output=True, text=True,
    )
    return target if result.returncode == 0 else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default="https://itc-guard.vercel.app",
        help="what to record (default: the published demo)",
    )
    args = parser.parse_args()

    started = time.time()
    webm = record(args.url, OUT / "itc-guard")
    print(f"\n  {webm.relative_to(ROOT)}  {webm.stat().st_size / 1024:.0f} KB")

    mp4 = to_mp4(webm, OUT / "itc-guard.mp4")
    if mp4:
        print(f"  {mp4.relative_to(ROOT)}  {mp4.stat().st_size / 1024:.0f} KB")
        poster = write_poster(mp4, OUT / "poster.jpg")
        if poster:
            print(f"  {poster.relative_to(ROOT)}  "
                  f"{poster.stat().st_size / 1024:.0f} KB")
    print(f"\n  recorded in {time.time() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
