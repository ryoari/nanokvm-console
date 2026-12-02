# Desktop stream (picture from the target, input through the NanoKVM)

Use this when the target cannot send video to the NanoKVM, for example a
desktop whose only USB-C port carries data but no DisplayPort. The target
streams its own screen over WebRTC. The console shows that stream. Keyboard and
mouse still go only through the NanoKVM USB connection and the Lean guard, so
the target sees an ordinary USB keyboard and mouse.

Limit: the picture exists only after the target's OS has started and you have
logged in. BIOS, boot, lock screen and UAC prompts are not visible. Input is
enabled only while the picture keeps updating; a frozen or stopped stream
disables it within about two seconds and does not re-enable it automatically.

## Target computer (Windows)

1. Install [MediaMTX](https://github.com/bluenviron/mediamtx/releases) and
   ffmpeg 6.0 or later (for `ddagrab`).
2. Copy `tools/desktop-stream/mediamtx.yml` next to `mediamtx.exe`. Replace
   `CHANGE_ME` with a long random viewer password. Run
   `mediamtx.exe mediamtx.yml` once in a terminal first: it must start without
   errors and keep ffmpeg running. Close it before step 3.
3. Run `tools/desktop-stream/setup.ps1 -Folder <that folder>` in an elevated
   PowerShell. It opens TCP 8889 and UDP 8189 on private networks only and
   starts MediaMTX at your logon.
4. Stop Windows from locking or sleeping on its own: Power → Screen and sleep →
   sleep Never; Accounts → Sign-in options → "If you've been away" Never;
   no screen-saver lock; Dynamic Lock off. Once Windows locks, the stream
   stops, input turns off, and you cannot type the PIN through the NanoKVM.
   You then need to unlock it at the desktop.
5. Make sure the network is set to Private (Settings → Network → your
   connection). The firewall rules only apply to private networks.
6. Use a single display, or mirror displays. The NanoKVM's absolute pointer
   covers the whole Windows desktop; with a second monitor the stream shows
   only one of them and clicks land offset.

Signaling is plain HTTP with the viewer login. Media is encrypted by WebRTC.
Use it on a trusted home network or over Tailscale.

## Operator profile

Add an `external_video` section to a private profile (mode 600):

```json
"external_video": {
  "whep_url": "http://DESKTOP_ADDRESS:8889/screen/whep",
  "username": "viewer",
  "password": "the viewer password"
}
```

With this section the console does not use the device's own capture. The
browser never chooses the stream address; the local server relays only the
WHEP offer to the profile's URL. Remove the section to use device video again.

## Check

1. Open the console with that profile and select **Connect / reconnect**.
2. Wait for "Desktop picture is live", then **Enable input**.
3. Move the pointer to each corner of the picture. The target's cursor should
   reach the same corner. If not, check the display layout (step 6 above).
4. Stop the "Desktop stream" scheduled task on the target. Input must turn off
   within about two seconds. Start the task again afterwards. (Do not test this
   with Win+L unless you are at the desktop: you could not unlock it remotely.)

## Let a Claude session operate the target (MCP)

`mcp/nanokvm_mcp.py` is an MCP server for Claude Code. It starts its own
private console (port 8767, state in `~/.local/state/nanokvm-console-mcp`) and
drives the console page in headless Chrome. Tools: `kvm_connect`,
`kvm_screenshot`, `kvm_status`, `kvm_click`, `kvm_move`, `kvm_drag`,
`kvm_scroll`, `kvm_type`, `kvm_key`, `kvm_release`, `kvm_disconnect`.

Every action is a browser event on the console's video element, so the same
rules apply: input only while the picture is live, every report checked by the
Lean guard, keys and buttons released on close. Escape cannot be sent (it turns
input off). Typing uses a US layout. Close any interactive console before a
Claude session connects: two consoles would hold two input connections.

Register it once:

```sh
claude mcp add nanokvm -- uv run -q --project "$HOME/nanokvm-console/mcp" nanokvm-mcp --profile "$HOME/.config/nanokvm-console/desktop.json"
```
