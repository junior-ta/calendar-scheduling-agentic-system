"""Test-only Playwright capture with a fake model and disposable fixture."""

from argparse import ArgumentParser
import json
from pathlib import Path
import shutil
import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright
import uvicorn

from calendar_web.app import ROOT, create_app
from tests.fakes import DEMO_REQUEST, FakeModel


def capture(output: Path, executable: str | None):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as directory, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        root = Path(directory)
        data = root / "data"
        shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("calendar_working.json*"))
        source = (data / "calendar.json").read_bytes()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = create_app(data_dir=data, log_dir=root / "logs", port=port,
                         model_factory=FakeModel, health_check=lambda: FakeModel.model_name)
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning",
                                               proxy_headers=False, access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started:
                if not thread.is_alive() or monotonic() >= deadline:
                    raise RuntimeError("Test server did not start")
                sleep(.02)
            with sync_playwright() as play:
                browser = play.chromium.launch(executable_path=executable)
                page = browser.new_page(viewport={"width": 1440, "height": 910}, device_scale_factor=1)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"http://127.0.0.1:{port}/")
                expect(page.locator("#health")).to_have_text("Local model ready")
                weekly = page.locator("#calendar-grid")
                expect(weekly.get_by_text("Research meeting")).to_be_visible()
                page.screenshot(path=output / "calendar-week.png", full_page=True, animations="disabled")

                picker = page.get_by_label("Scheduling model")
                picker.select_option("bullsai")
                key = page.get_by_label("BullsAI API key")
                expect(key).to_have_attribute("type", "password")
                page.get_by_role("button", name="Try sample request").click()
                assert key.evaluate("(input) => input.validity.valueMissing")
                expect(page.locator("#review")).to_be_hidden()
                key.fill("test-only-secret")
                picker.select_option("local")
                expect(key).to_be_hidden()
                expect(key).to_have_value("")
                page.locator("#request").fill("")
                page.get_by_role("button", name="Try sample request").click()
                expect(page.get_by_role("textbox")).to_have_value(DEMO_REQUEST)
                expect(page.get_by_role("heading", name="Review changes")).to_be_visible()
                expect(page.locator("#comparison").get_by_text("Added", exact=True)).to_be_visible()
                expect(page.locator("#comparison").get_by_text("Moved from 10:00 AM")).to_be_visible()
                expect(page.locator("#comparison").get_by_text("Lecture", exact=True)).to_have_count(2)
                assert not (data / "calendar_working.json").exists()
                expect(weekly.get_by_text("Advisor meeting")).to_have_count(0)
                page.screenshot(path=output / "calendar-review.png", full_page=True, animations="disabled")

                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.locator("#day-agenda").get_by_text("Research meeting")).to_be_visible()
                expect(page.get_by_role("button", name="Next day")).to_be_visible()
                page.get_by_role("button", name="Next day").click()
                expect(page.locator("#date-range")).to_contain_text("Nov 11")
                page.get_by_role("button", name="Previous day").click()
                assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(path=output / "calendar-mobile.png", full_page=True, animations="disabled")

                page.set_viewport_size({"width": 1440, "height": 910})
                page.get_by_role("button", name="Approve & save").click()
                expect(page.get_by_role("status").filter(has_text="Saved to the working calendar.")).to_be_visible()
                expect(weekly.get_by_text("Advisor meeting")).to_be_visible()
                page.screenshot(path=output / "calendar-saved.png", full_page=True, animations="disabled")

                saved = {event["title"]: event for event in json.loads((data / "calendar_working.json").read_bytes())}
                assert saved["Advisor meeting"]["start"] == "2026-11-10T10:00:00-05:00"
                assert saved["Research meeting"]["start"] == "2026-11-10T11:00:00-05:00"
                assert (data / "calendar.json").read_bytes() == source
                page.reload()
                expect(weekly.get_by_text("Advisor meeting")).to_be_visible()
                expect(weekly.locator(".event").filter(has_text="Research meeting")).to_contain_text("11:00 AM")
                assert not errors, errors
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=8)
    print("Browser review, save, working-copy contents, reload and narrow layout verified.")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "ui")
    parser.add_argument("--browser-executable", help="Path to an existing Chromium-based browser")
    args = parser.parse_args()
    capture(args.output, args.browser_executable)
