"""MCP server: see and operate the target through the NanoKVM console.

It starts a private nanokvm-console process and drives that console's own page
in headless Chrome. Every keyboard and mouse action is a real browser event on
the console's video element, so the console's existing rules still apply:
input only while the picture is live and updating, the Lean guard validates
every report, and closing releases all keys and buttons.

The profile path comes only from the command line. Nothing is written to stdout
except MCP messages; child process output goes to a private log file.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations
from playwright.async_api import async_playwright

MAX_EDGE = 1568
SETTLE = 0.5
KEY_GAP = 0.02

# US layout: character -> (KeyboardEvent.code, needs Shift).
CHARS: dict[str, tuple[str, bool]] = {" ": ("Space", False), "\n": ("Enter", False), "\t": ("Tab", False)}
for c in "abcdefghijklmnopqrstuvwxyz":
    CHARS[c] = (f"Key{c.upper()}", False)
    CHARS[c.upper()] = (f"Key{c.upper()}", True)
for i, (plain, shifted) in enumerate(zip("1234567890", "!@#$%^&*()")):
    code = f"Digit{(i + 1) % 10}"
    CHARS[plain] = (code, False)
    CHARS[shifted] = (code, True)
for code, plain, shifted in [
    ("Minus", "-", "_"), ("Equal", "=", "+"), ("BracketLeft", "[", "{"), ("BracketRight", "]", "}"),
    ("Backslash", "\\", "|"), ("Semicolon", ";", ":"), ("Quote", "'", '"'), ("Backquote", "`", "~"),
    ("Comma", ",", "<"), ("Period", ".", ">"), ("Slash", "/", "?"),
]:
    CHARS[plain] = (code, False)
    CHARS[shifted] = (code, True)

MODIFIERS = {
    "ctrl": "ControlLeft", "control": "ControlLeft", "shift": "ShiftLeft", "alt": "AltLeft",
    "win": "MetaLeft", "meta": "MetaLeft", "super": "MetaLeft", "cmd": "MetaLeft", "windows": "MetaLeft",
}
NAMED = {n.lower(): n for n in [
    "Enter", "Backspace", "Tab", "Space", "Delete", "Insert", "Home", "End", "PageUp", "PageDown",
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "CapsLock", *[f"F{i}" for i in range(1, 13)],
]}
NAMED.update({"up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
              "return": "Enter", "del": "Delete", "pgup": "PageUp", "pgdn": "PageDown"})

# Count input acknowledgements from the console server without changing the page.
INIT = r"""(()=>{const Native=window.WebSocket;window.__kvm={accepted:0,rejected:0};
window.WebSocket=class extends Native{constructor(...a){super(...a);this.addEventListener('message',e=>{
try{const v=JSON.parse(e.data);if(v.type==='input-status'){if(v.accepted)__kvm.accepted++;else __kvm.rejected++}}catch{}})}}})()"""
STATE = r"""()=>{const w=consoleWorkbench,s=w.current;return {connected:!!s,ready:w.videoReady(),armed:!!(s&&s.armed),
fresh:!!(s&&s.fresh),external:!!(s&&s.external),message:document.getElementById('consoleMessage').textContent,
phase:document.getElementById('connectionState').textContent,width:w.video.videoWidth,height:w.video.videoHeight,
rejected:__kvm.rejected,accepted:__kvm.accepted}}"""
SHOT = r"""(maxEdge)=>{const v=document.getElementById('consoleVideo');const W=v.videoWidth,H=v.videoHeight;
const s=Math.min(1,maxEdge/Math.max(W,H));const c=document.createElement('canvas');c.width=Math.round(W*s);c.height=Math.round(H*s);
c.getContext('2d').drawImage(v,0,0,c.width,c.height);return {data:c.toDataURL('image/jpeg',0.85),w:c.width,h:c.height,W,H}}"""
POINT = r"""([nx,ny])=>{const v=document.getElementById('consoleVideo');const r=v.getBoundingClientRect();
const s=Math.min(r.width/v.videoWidth,r.height/v.videoHeight);const w=v.videoWidth*s,h=v.videoHeight*s;
return [r.left+(r.width-w)/2+nx*w, r.top+(r.height-h)/2+ny*h]}"""


class KvmError(Exception):
    pass


class Session:
    def __init__(self, profile: Path, port: int, state_dir: Path, console: str, chrome: str):
        self.profile, self.port, self.state_dir = profile, port, state_dir
        self.console, self.chrome = console, chrome
        self.proc: subprocess.Popen | None = None
        self.pw = self.browser = self.page = None
        self.shot = (0, 0)  # size of the last screenshot sent to the client
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        if self.page:
            return
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = open(self.state_dir / "mcp-children.log", "ab")
        self.proc = subprocess.Popen(
            [self.console, "--profile", str(self.profile), "--state-dir", str(self.state_dir), "--port", str(self.port)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        record = self.state_dir / "launch.json"
        url = None
        for _ in range(100):
            if self.proc.poll() is not None:
                raise KvmError(f"Console exited during start; see {self.state_dir / 'mcp-children.log'}.")
            try:
                r = json.loads(record.read_text())
                if r.get("pid") == self.proc.pid and r.get("mode") == "live":
                    url = r["url"]
                    break
            except (OSError, ValueError, KeyError):
                pass
            await asyncio.sleep(0.1)
        if not url:
            await self.stop()
            raise KvmError("Console did not start in time.")
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(
            executable_path=self.chrome, headless=True,
            args=["--autoplay-policy=no-user-gesture-required"])
        context = await self.browser.new_context(viewport={"width": 1600, "height": 1100}, service_workers="block")
        await context.add_init_script(INIT)
        self.page = await context.new_page()
        await self.page.goto(url)
        await self.page.wait_for_function("()=>typeof consoleWorkbench!=='undefined'&&!consoleWorkbench.unavailable", timeout=10000)

    async def stop(self) -> None:
        try:
            if self.page and await self.state_page_ok():
                await self.page.click("#consoleClose", timeout=3000)
                await asyncio.sleep(1)
        except Exception:
            pass
        for closer in (self.browser and self.browser.close, self.pw and self.pw.stop):
            if closer:
                try:
                    await closer()
                except Exception:
                    pass
        self.page = self.browser = self.pw = None
        if self.proc and self.proc.poll() is None:
            # SIGTERM lets the console send neutral reports before it exits.
            self.proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.to_thread(self.proc.wait, 15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    async def state_page_ok(self) -> bool:
        try:
            return (await self.state())["connected"]
        except Exception:
            return False

    async def state(self) -> dict:
        if not self.page:
            raise KvmError("Not connected. Call kvm_connect first.")
        return await self.page.evaluate(STATE)

    async def connect(self) -> dict:
        await self.start()
        s = await self.state()
        if s["ready"]:
            return s
        await self.page.click("#consoleConnect")
        for _ in range(60):
            await asyncio.sleep(0.5)
            s = await self.state()
            if s["ready"]:
                return s
            if s["phase"] == "Connection error" and "Recovery attempt" not in s["message"]:
                raise KvmError(s["message"])
        raise KvmError(f"No live picture after 30 s: {s['message']}")

    async def screenshot(self) -> tuple[Image, str]:
        s = await self.state()
        if not s["ready"]:
            raise KvmError(f"No live picture: {s['message']}")
        r = await self.page.evaluate(SHOT, MAX_EDGE)
        self.shot = (r["w"], r["h"])
        data = base64.b64decode(r["data"].split(",", 1)[1])
        note = (f"Screenshot {r['w']}x{r['h']} (target {r['W']}x{r['H']}). "
                f"Give coordinates in this screenshot's pixels.")
        return Image(data=data, format="jpeg"), note

    async def armed(self) -> None:
        """Enable input if needed; refuse unless the picture is live."""
        s = await self.state()
        if not s["ready"]:
            raise KvmError(f"Input refused: no live picture. {s['message']}")
        if not self.shot[0]:
            raise KvmError("Take a screenshot first so coordinates have a reference.")
        if not s["armed"]:
            await self.page.click("#consoleArm")
            await self.page.wait_for_function("()=>consoleWorkbench.current?.armed===true", timeout=5000)
        await self.page.focus("#consoleVideo")

    async def point(self, x: float, y: float) -> tuple[float, float]:
        w, h = self.shot
        if not (0 <= x < w and 0 <= y < h):
            raise KvmError(f"Point ({x}, {y}) is outside the last screenshot ({w}x{h}).")
        return tuple(await self.page.evaluate(POINT, [(x + 0.5) / w, (y + 0.5) / h]))

    async def checked(self, action) -> str:
        await self.armed()
        before = await self.state()
        await action()
        await asyncio.sleep(0.15)
        after = await self.state()
        if after["rejected"] > before["rejected"]:
            raise KvmError("The console rejected an input event. Input was disabled; check the screen.")
        if not after["armed"]:
            raise KvmError(f"Input turned off during the action: {after['message']}")
        return f"Sent ({after['accepted'] - before['accepted']} reports accepted)."


def build(session: Session) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            await session.stop()

    mcp = MCPServer(
        name="nanokvm",
        instructions=(
            "Operates a real computer through a NanoKVM: a hardware USB keyboard and mouse plus a live view "
            "of its screen. Call kvm_connect, then kvm_screenshot, and use coordinates from the most recent "
            "screenshot. Take a fresh screenshot after each action before deciding the next one. Input works "
            "only while the picture is live. Ask the user before actions with lasting effects (deleting, "
            "sending, purchasing, changing settings, running commands). Escape cannot be sent: it is reserved "
            "to turn input off. Call kvm_disconnect when finished."),
        lifespan=lifespan,
    )
    destructive = ToolAnnotations(destructiveHint=True, readOnlyHint=False, openWorldHint=True)
    readonly = ToolAnnotations(readOnlyHint=True)

    async def guarded(fn):
        async with session.lock:
            try:
                return await fn()
            except KvmError as e:
                return f"Error: {e}"

    async def with_shot(text: str, screenshot: bool):
        if not screenshot:
            return text
        await asyncio.sleep(SETTLE)
        image, note = await session.screenshot()
        return [f"{text} {note}", image]

    @mcp.tool(annotations=readonly)
    async def kvm_connect():
        """Connect to the target and return a screenshot. Input stays off until an input tool is used."""
        async def run():
            s = await session.connect()
            image, note = await session.screenshot()
            return [f"Connected. Picture {s['width']}x{s['height']}. {note}", image]
        return await guarded(run)

    @mcp.tool(annotations=readonly)
    async def kvm_screenshot():
        """Return the current screen of the target."""
        async def run():
            image, note = await session.screenshot()
            return [note, image]
        return await guarded(run)

    @mcp.tool(annotations=readonly)
    async def kvm_status() -> str:
        """Report connection, picture and input state."""
        async def run():
            return json.dumps({k: v for k, v in (await session.state()).items() if k not in ("accepted", "rejected")})
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_click(x: float, y: float, button: str = "left", double: bool = False, screenshot: bool = True):
        """Click at (x, y) in the last screenshot's pixels. button: left, right or middle."""
        if button not in ("left", "right", "middle"):
            return "Error: button must be left, right or middle."
        async def run():
            cx, cy = await session.point(x, y)
            async def act():
                await session.page.mouse.move(cx, cy)
                await session.page.mouse.click(cx, cy, button=button, click_count=2 if double else 1)
            return await with_shot(await session.checked(act), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_move(x: float, y: float, screenshot: bool = False):
        """Move the pointer to (x, y) in the last screenshot's pixels, without clicking."""
        async def run():
            cx, cy = await session.point(x, y)
            return await with_shot(await session.checked(lambda: session.page.mouse.move(cx, cy)), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_drag(x1: float, y1: float, x2: float, y2: float, screenshot: bool = True):
        """Drag with the left button from (x1, y1) to (x2, y2) in the last screenshot's pixels."""
        async def run():
            a = await session.point(x1, y1)
            b = await session.point(x2, y2)
            async def act():
                m = session.page.mouse
                await m.move(*a); await m.down(); await m.move(*b, steps=12); await m.up()
            return await with_shot(await session.checked(act), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_scroll(x: float, y: float, notches: int, screenshot: bool = True):
        """Scroll at (x, y). Positive notches scroll down, negative scroll up (at most 20)."""
        if not -20 <= notches <= 20 or notches == 0:
            return "Error: notches must be between -20 and 20, not 0."
        async def run():
            cx, cy = await session.point(x, y)
            async def act():
                await session.page.mouse.move(cx, cy)
                for _ in range(abs(notches)):
                    await session.page.mouse.wheel(0, 100 if notches > 0 else -100)
                    await asyncio.sleep(0.05)
            return await with_shot(await session.checked(act), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_type(text: str, screenshot: bool = True):
        """Type text on a US keyboard layout. Supports printable ASCII, newline (Enter) and tab.
        Text goes wherever the target's keyboard focus is; check the screenshot first."""
        bad = sorted({c for c in text if c not in CHARS})
        if bad:
            return f"Error: unsupported characters {bad!r}. Only printable ASCII, newline and tab."
        if len(text) > 2000:
            return "Error: at most 2000 characters per call."
        async def run():
            async def act():
                k = session.page.keyboard
                for c in text:
                    code, shift = CHARS[c]
                    if shift:
                        await k.down("ShiftLeft")
                    await k.press(code)
                    if shift:
                        await k.up("ShiftLeft")
                    await asyncio.sleep(KEY_GAP)
            return await with_shot(await session.checked(act), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=destructive)
    async def kvm_key(combo: str, screenshot: bool = True):
        """Press a key or combination, e.g. "Enter", "Ctrl+C", "Alt+Tab", "Win+R", "Ctrl+Shift+T", "F5".
        Modifiers: Ctrl, Shift, Alt, Win. Keys: letters, digits, punctuation, Enter, Backspace, Tab, Space,
        Delete, Insert, Home, End, PageUp, PageDown, arrows, CapsLock, F1-F12. Escape is not available."""
        parts = [p.strip() for p in combo.split("+") if p.strip()]
        if not parts:
            return "Error: empty key combination."
        mods, key = [], None
        for p in parts:
            low = p.lower()
            if low in ("esc", "escape"):
                return "Error: Escape is reserved by the console to turn input off and cannot be sent."
            if low in MODIFIERS and MODIFIERS[low] not in mods:
                mods.append(MODIFIERS[low])
            elif key is None and (low in NAMED or (len(p) == 1 and p.lower() in CHARS)):
                key = NAMED.get(low) or CHARS[p.lower()][0]
            else:
                return f"Error: unsupported key {p!r} in {combo!r}."
        async def run():
            async def act():
                k = session.page.keyboard
                for m in mods:
                    await k.down(m)
                if key:
                    await k.press(key)
                for m in reversed(mods):
                    await k.up(m)
            return await with_shot(await session.checked(act), screenshot)
        return await guarded(run)

    @mcp.tool(annotations=readonly)
    async def kvm_release() -> str:
        """Turn input off and release all keys and buttons. The connection stays open."""
        async def run():
            if session.page:
                await session.page.focus("#consoleVideo")
                await session.page.keyboard.press("Escape")
            return "Input is off."
        return await guarded(run)

    @mcp.tool(annotations=readonly)
    async def kvm_disconnect() -> str:
        """Close the console. All keys and buttons are released."""
        async def run():
            await session.stop()
            return "Disconnected."
        return await guarded(run)

    return mcp


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--profile", required=True, help="absolute path to a private console profile")
    p.add_argument("--port", type=int, default=8767)
    p.add_argument("--state-dir", default=str(Path.home() / ".local/state/nanokvm-console-mcp"))
    p.add_argument("--console", default=shutil.which("nanokvm-console") or "nanokvm-console")
    p.add_argument("--chrome", default=os.environ.get("CHROME") or shutil.which("google-chrome") or shutil.which("chromium"))
    a = p.parse_args()
    profile = Path(a.profile).expanduser()
    if not profile.is_absolute() or not profile.is_file():
        sys.exit("--profile must be an existing absolute path.")
    if not a.chrome:
        sys.exit("Chrome or Chromium not found; pass --chrome.")
    build(Session(profile, a.port, Path(a.state_dir).expanduser(), a.console, a.chrome)).run("stdio")


if __name__ == "__main__":
    main()
