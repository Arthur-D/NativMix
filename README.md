# NativMix

NativMix is a hardware-based volume mixer for Linux, built with PyQt6. It connects physical Arduino potentiometers via USB to PipeWire/PulseAudio, giving you per-app volume control through real faders. Each channel can be mapped to one or more apps, a hardware device, or the system master. **Virtual Sinks** isolate apps in a dedicated PipeWire null-sink so seek-related volume spikes never reach your ears — the hardware fader controls the sink, the app stays at unity gain inside. New streams are caught and muted instantly (Two-Stage Mute-Catch) before metadata is available, then released at the correct fader level. MIDI CC controllers are supported natively alongside the Arduino, with MIDI-Learn and a built-in virtual MIDI port. The GUI follows your system theme automatically via the XDG Desktop Portal and works on KDE, GNOME, and any XDG-compliant desktop including Wayland.

## About this fork

This repository is a fork of
[knoellix/NativMix](https://github.com/knoellix/NativMix). Compared with upstream, its main user-facing
additions are:

| Area | Difference from upstream |
| ---- | ------------------------ |
| Installation and PipeWire | Flatpak packaging and PipeWire-focused compatibility for sandboxed environments such as Bazzite. Native graph discovery uses `pw-dump`; volume writes can use PipeWire's Pulse compatibility API. Flatpak autostart is requested through the XDG Desktop Background portal. |
| Routing ownership | Configured and effective routing-owner modes: *Auto*, *NativMix*, *Easy Effects*, and *None*. The owner can change without restarting. Streams already held by Easy Effects are left in place, and a regular app can pause only NativMix automatic routing from its right-click menu while volume and mute remain active. |
| Channel layout | Channel strips can be reordered per profile from the drag handle at the top of each strip, by keyboard, or from its context menu. Visual order does not renumber hardware channels or MIDI bindings. |
| Shared control targets | Multiple controls can target the same regular app, exact hardware sink/source, *System Master*, or *Other Apps*. MIDI-feedback siblings stay synchronized if *Sync position to MIDI controller* is turned on in *Settings*. If it's off, the last control moved wins. |
| Profiles and MIDI | More robust profile reconciliation, dynamic MIDI channels, stable channel identities, and preservation of live MIDI bindings when channels are added, including hybrid and MIDI-only setups. |
| Virtual sinks | Capability-aware V-Sink handling with deduplication and stale-sink cleanup across profiles and routing owners. |

The upstream [installation guide](https://github.com/knoellix/NativMix/wiki/EN-Installation) and
[wiki](https://github.com/knoellix/NativMix/wiki/) remain useful for native packages. The fork's
[release page](https://github.com/Arthur-D/NativMix/releases) also provides downloadable Flatpak bundles for
immutable distributions such as Bazzite and other portable installs. Report fork-specific bugs or behavior in
[Arthur-D/NativMix Issues](https://github.com/Arthur-D/NativMix/issues). See the
[full upstream-to-fork comparison](https://github.com/knoellix/NativMix/compare/main...Arthur-D:main) for the
complete history; this summary intentionally covers capabilities rather than every change.

![NativMix Icon](assets/icon.png)

<div align="center">

| USB MIDI controller |
| ------------------- |
| ![NativMix USB MIDI controller](assets/mixer.jpg) |

| Breeze Theme (Native) | Iridescent Theme |
| --------------------- | ---------------- |
| ![Breeze Theme](assets/Breeze.jpg) | ![Iridescent Theme](assets/Iridescent_Lightly_3.jpg) |

| Settings & mixer (Full UI) |
| ---------------------------- |
| ![NativMix settings and mixer view](assets/nothing.jpg) |

</div>

---

## Status

> MIDI stability data is still being collected — share feedback in [Discussions](https://github.com/Arthur-D/NativMix/discussions).
>
> **Note on "Stable":** Unless otherwise noted, "Stable" means the package installs and no obvious errors appear on first use. Only **Arch Linux / CachyOS** is daily-driven and tested in production.


| OS                       | Status     | Notes                                                                                       |
| ------------------------ | ---------- | ------------------------------------------------------------------------------------------- |
| **Arch Linux / CachyOS** | ✅ Stable   | Upstream-maintained AUR package, daily driver                                                |
| **Ubuntu 25.04 / 25.10** | ✅ Stable   | OBS package, tested on Pop!_OS                                                              |
| **Ubuntu 24.04 / 24.10** | ✅ Stable   | OBS package                                                                                 |
| **Linux Mint 22**        | ✅ Stable   | Uses Ubuntu 24.04 OBS package                                                               |
| **Pop!_OS**              | ✅ Stable   | COSMIC desktop, GUI tested, no log errors                                                   |
| **openSUSE Tumbleweed**  | ✅ Stable   | OBS package, GUI tested, no log errors                                                      |
| **openSUSE Slowroll**    | ❓ Untested | OBS package                                                                                 |
| **Fedora 42 / 43 / 44**  | ⚠️ See note | OBS package; 42/43 core functions tested, 44 untested — PortMidi fallback if RtMidi is unavailable |
| **Debian 12 / 13**       | ✅ Stable   | OBS package — based on Ubuntu compatibility                                                 |
| **Raspberry Pi OS**      | ❓ Untested | OBS package — no Pi test hardware available                                                 |
| **Windows 10 / 11**      | ✅ Stable   | GitHub Release installer — not daily-driven by the maintainer (no V-Sinks, no virtual MIDI) |


> **Windows — feedback welcome!** Quick notes (works / breaks where) belong in [Discussions](https://github.com/Arthur-D/NativMix/discussions). Concrete bugs with repro steps please as an [Issue](https://github.com/Arthur-D/NativMix/issues). Mute hotkeys: right-click a channel mute button (Learn/Clear). Extra tips: [Windows AutoHotkey wiki](https://github.com/knoellix/NativMix/wiki/EN-Windows-AutoHotkey).


| Desktop Environment | Status   | Notes                                                                                                                                                                                            |
| ------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **KDE Plasma**      | ✅ Stable | Wayland + X11, daily driver                                                                                                                                                                      |
| **COSMIC**          | ✅ Stable | Tested on Pop!_OS                                                                                                                                                                                |
| **GNOME**           | ✅ Stable | Wayland — sluggish system volume via NativMix reported and fixed in v1.0.14 ([#19](https://github.com/knoellix/NativMix/issues/19), thanks [@AdityaHebballe](https://github.com/AdityaHebballe)) |
| **Hyprland**        | ✅ Stable | Wayland — community-confirmed on Arch; suspend with Arduino fixed in v1.0.16 ([#27](https://github.com/knoellix/NativMix/issues/27), thanks [@clombt](https://github.com/clombt))               |


> **MIDI backend:** NativMix prefers RtMidi on every platform. The Flatpak bundles
> RtMidi for hotplug-safe physical and virtual MIDI. On Linux, physical devices
> use JACK when available (including PipeWire's JACK compatibility interface),
> making PipeWire Bluetooth MIDI devices such as WIDI Uhost visible. If JACK
> cannot be initialized, NativMix falls back to RtMidi/ALSA. The virtual port
> continues to use ALSA. Restart NativMix to retry JACK after enabling it.
> Fedora/Nobara packages may
> use an explicit PortMidi compatibility fallback when `python-rtmidi` is not
> installed; that fallback cannot safely support USB hot-unplug and has no
> virtual MIDI port.
> Fedora 44 is listed as a packaging target but has not been maintainer-tested.
> Quick notes in [Discussions](https://github.com/Arthur-D/NativMix/discussions); bugs as an [Issue](https://github.com/Arthur-D/NativMix/issues).

### Compact mixer interface

Each channel keeps mute and volume visible. Turn on **Edit Channels** to show
its assignment and **Options** controls. **Add Channel** adds MIDI
channels and is disabled in USB-only mode, where the Arduino defines the channels. Open the assignment menu to select multiple apps or one audio device, then **Apply selection**.
Closing the menu without applying leaves the current mapping unchanged. Saved
apps and devices remain selectable when offline. **System Master** and **Other
Apps** are exclusive targets and replace other selections.

Each channel's **Options** menu collects inversion, **V-Sink**, routing pause and reorder
actions. Double-click a channel name to edit its name and label color.
**Edit Channels** also exposes per-channel MIDI bindings. Click unused strip space to
select channels for bulk actions. **Compact** hides assignments and editing controls
without changing them. The drag handle still supports drag and keyboard reordering.

The profile selector switches profiles; the **Profile** menu beside it creates,
duplicates, renames, saves or deletes them. **Settings** shows or hides the single settings
sidebar, organized into **Audio**, **Controllers**, **Remote**, **Profile MIDI**,
**Appearance & behavior**, and **Debug**. Drag the divider between the sidebar
and mixer to resize it. Sidebar visibility, size, and each group's expanded or
collapsed state are restored on restart. Compact mode leaves the sidebar unchanged;
hide it with **Settings**.
The **Compact** and **Stay open** toggles live under **Appearance & behavior**.
**Rows** arranges channels in evenly sized horizontal rows, with vertical scrolling
when the window is too short to fit them. The row preference is saved locally.
Compact temporarily suspends **Prevent resizing** and disables its toggle without
changing the saved preference. Leaving Compact restores the normal size and the
previous resize-lock selection.
On platforms where **Prevent moving** is unavailable with system decorations,
**Show titlebar and frame** temporarily suspends it without changing the saved
preference. Hiding the titlebar and frame restores the previous move-lock selection.
The sidebar starts at a 240-pixel preferred width, expanding only as
needed for the current font and controls. Existing saved widths are preserved;
drag the divider to shrink a previously wider sidebar.
Channel strips use a tighter seven-character font-relative width, growing only
when needed to fit native MIDI controls. The **App** assignment button still
supports both applications and audio devices.
The **Add Channel** and **Edit Channels** actions sit to the right of the
**Local / Remote** mixer and profile selectors in the top bar. The profile label
identifies whether profiles belong to this computer or the remote receiver.
The selected mixer is restored
on restart. The selector remains visible while Remote Send is enabled or Remote is
selected. If Remote is unavailable, its mixer area explains the problem until
synchronization recovers; switching to Local is always an explicit choice.
Hiding Settings removes the sidebar completely so channels use the full mixer
width. Selected-channel delete and learn actions appear in the top bar, right of
**Add Channel** and **Edit Channels**. Each channel's
speaker icon beside its volume percentage toggles mute; muted percentages are
struck through and the icon changes to a muted speaker.
Click unused channel-strip space to select a channel and click it again to deselect
it. Drag the handle at the top of any strip to reorder it without changing its
assignments; no prior selection is needed, and neighboring strips slide aside
unless desktop animations are disabled. Faders and buttons retain their normal behavior.
Double-click a channel name to open one dialog for its name and label color;
**Use theme** restores the default background.
Only the name label is colored, with black or white text for contrast. A selected
strip has a matching color border, or the theme accent when no custom color is set.
Colors are saved per profile and can also be edited remotely when the receiver
allows remote editing.
Both remote endpoints need a version supporting channel colors to share colored
profiles; the color action is disabled for older receivers.

Audio, controller, and remote status remain visible when their groups are collapsed.
Unassigned channels grey out as soon as they load, including in compact mode.
Audio-target notifications and terminal warnings appear only when a USB, MIDI, or on-screen
fader is used. Each adjustment shows a large **No audio target** on-screen
notification for five seconds,
even when the mixer is hidden; further adjustments restart its duration.
Rapid controller changes show the most recently moved channel, including when
MIDI observations are coalesced before the GUI processes them.
The notification does not take keyboard focus or block controls.
It uses a non-activating tooltip-style window and is raised on updates so
interacting with another channel does not leave it behind the mixer.
It shows only the channel and warning status, with target names when unavailable;
assignment guidance and detailed diagnostics remain in the terminal.
Using an unassigned fader also logs a rate-limited warning; open **Edit
Channels** and select an app or audio device to resolve it. A MIDI control with
no binding shows the same temporary notification with its MIDI channel and CC
number and logs it to the terminal. Use MIDI Learn to assign it. Using a channel
whose saved app or device is unavailable instead greys out that channel and
shows **Audio target unavailable**, identifying which target needs attention.
Unavailable-target warnings wait one second after the first adjustment and
recheck availability before notifying, avoiding flashes while a new stream is
being discovered. Further adjustments do not postpone that check. Apps such as
Discord may be open without exposing an audio stream; play audio in the app
before expecting its saved assignment to resolve.
Saved assignments and mute state are preserved; channel colors return when the
target becomes available again. Desktop compositors may restrict overlay
placement or stacking.
Remote channels follow the same use-triggered audio-target warnings, using the
receiver's assignments for forwarded MIDI input and live volume updates.
Initial snapshots and reconnects do not mark unused remote channels as used.
The same HUD keeps **Controller unavailable** visible when a configured USB,
physical MIDI, or selected remote-receive controller is missing, including at
startup, until it reconnects or the input is disabled or changed. Background
retries do not repeat the warning. Temporary audio-target and MIDI-control
notifications still last five seconds, then return to the controller warning
if it is still missing. Disabled inputs, virtual MIDI ports, and remote
receivers without a selected peer do not trigger controller warnings. For
graphical-only mixing on Linux, select **MIDI Only** and **NativMix (Virtual Port)**;
enabled USB inputs or selected remote controllers are still monitored separately.
The sidebar scrolls only when its contents exceed the available height. In narrow
windows it moves below the mixer, with a draggable horizontal divider; channel
strips still scroll without squeezing the faders.

### MIDI media play/pause (Linux)

In **Edit** mode, use the play icon's MIDI Learn button below a MIDI channel's
volume and mute bindings. It controls media players matching that channel's
existing application assignments, such as Spotify or Firefox. The arrow menu
offers **Momentary** (press/release), **Toggle** (alternating values), MIDI channel
selection, and **Clear**. Channel media bindings are saved with the profile.

For a general media button, use **Settings → Profile MIDI → Active media
play/pause**. This binding is global. Both kinds prefer a playing player; when
none is playing, they prefer their last successfully controlled player, then a
paused player. Ties use a stable alphabetical player order. Only one player is
controlled per press.

Playback uses [MPRIS](https://specifications.freedesktop.org/mpris/latest/), so a
paused player can be found even without an audio stream. Browser playback depends
on the browser exposing a media session; individual tabs may not be separately
addressable. An absent or unresponsive mapped app is ignored: NativMix never
launches it or falls back to an unrelated app. The mapping stays saved and works
again when the player becomes available. Status appears in the Profile MIDI
section. Audio devices and special volume targets such as System Master are not
media players; use the Active media binding for general playback control.

If multiple functions use the same MIDI channel and CC, Settings shows a
warning naming the affected actions. Overlapping actions may run together;
the active-media binding takes precedence over channel-media bindings. Profile
switch CCs apply on every MIDI channel. Clear or change a binding to remove
the warning.

With remote MIDI, configure these bindings on the receiving Linux computer;
playback happens there. Media-binding editing is not part of remote mixer sync.
Use a separate CC from volume, mute, and profile switching for each media button.

### Remote controller over a trusted LAN

NativMix can mirror and control another computer's GUI mixer without any attached
hardware. A physical MIDI controller is optional. Both computers must run this fork:

All remote settings are in the mixer sidebar's expandable **Remote** group: Send/Receive switches,
connection details, profile-editing permission, and sleep prevention.
Choose the mixer and local MIDI controller target with **Local / Remote** above the mixer.
Expand the group to configure the connection; status remains visible when collapsed.
The sidebar uses the available window height and scrolls only when its contents do not fit.
Logging, the log-folder shortcut, and the Reset Audio and Reset MIDI actions live in
the sidebar's collapsible **Debug** group. Reset Audio is the local panic action:
it moves apps to the default output, removes V-Sinks, and resets mappings.

1. On the sending computer, enable **Send** under **Remote**.
   Any input mode works for GUI control, including USB Only. To also forward a
   physical MIDI controller, choose USB + MIDI or MIDI Only and select its device.
2. On the receiving computer that owns the audio, enable
   **Receive** under **Remote**, enable **Allow profile edits**, choose the discovered
   sending computer, and press **Connect**.
3. Once the receiver snapshot is available, choose **Remote** above the mixer as the mixer
   and MIDI controller target. The sending computer shows **Controlling _receiver_ - _profile_**. Its mixer
   now mirrors the receiving computer's profiles, channel order and labels, mappings,
   target availability, volumes, mutes, MIDI bindings, V-Sinks, and routing-pause
   state.

The receiving computer remains authoritative. Profile create/duplicate/rename/select/delete,
restore-fader settings, direct profile CC, MIDI channel add/delete, channel
labels/inversion/mode/order, app or device mappings, V-Sinks, Easy Effects
routing pause, volume/mute bindings, and runtime faders/mutes can be edited from
the sending computer. Each GUI gesture is a revisioned typed command; the sending computer displays
the committed value only after the receiver publishes canonical state and
acknowledges it. Conflicts, gaps, timeouts, receiver restarts, and hash failures
discard pending assumptions and request a fresh snapshot instead of overwriting
a newer receiver edit.

**Send** and **Receive** are independent switches and can be enabled together.
Local audio and control remain available while either or both are enabled.
The **Local / Remote** selector above the mixer chooses the displayed mixer and the
destination of physical MIDI input; it does not send the same gesture to both.
Incoming remote control always operates this computer's local mixer, regardless
of the displayed target. USB/Arduino input continues to operate local audio.

The mirrored model is memory-only. It never writes the sending computer's profiles or
receiver-owned mixer settings and never controls the sending computer's audio. Leaving Send
mode, disconnecting, or losing the selected session immediately restores the
untouched local mixer. Reconnection always starts from a new receiver snapshot.
A saved **Remote** selection takes effect again when the remote mixer reconnects.
Computer-specific settings such as its input/controller device, remote role,
sleep prevention, theme, updates, and window behavior remain local. The global
next/previous-profile CC is also local and is not mirrored.

Remote mode carries MIDI Control Change messages over AppleMIDI/RTP-MIDI on
IPv4. It is available on Linux (including the Flatpak) and Windows. The first
version is intentionally a NativMix controller link, not a general network MIDI
bridge: notes, SysEx, manual IP endpoints, IPv6, relays, NAT traversal, and
Internet operation are not supported.

Physical controller latency follows a strict split path: AppleMIDI applies each
CC to receiver audio immediately and exactly once; only after that write does
the receiver publish its coalesced, revisioned canonical volume state over TCP.
The sender GUI and reverse motor-fader feedback consume that canonical state
asynchronously. Revisions and transport generations reject stale updates, so
mock timing tests verify ordering and convergence rather than claiming physical
network or hardware latency.

> **Trusted local network only. Traffic is not encrypted or authenticated.**
> Full profile, application, device, mixer-state, and command data can be
> observed or spoofed by LAN participants. Do not expose or forward these ports
> to the Internet.

Discovery uses multicast DNS on UDP 5353. Send listens on UDP 5004 and 5005;
Receive uses separate dynamically allocated UDP ports, so both can coexist.
Mixer synchronization uses TCP 5006 inbound on the
controller/sender. Allow these ports only between trusted local machines if a
firewall blocks the connection; never expose or forward them. Peer selection is explicit, and
automatic reconnect applies only to the laptop previously chosen by the user.
While either Send or Receive is selected, NativMix prevents system suspend by
default, including while waiting for or reconnecting to the peer. This does not
prevent display power saving, blanking, or screen locking, and can be disabled
with **Prevent system sleep while remote control is active**. A suspended
controller cannot reliably wake for, observe, or replay the first MIDI/network
events, so disabling this option can still lose controller changes.
If discovery fails, confirm both machines are on the same local network, client
isolation is disabled on the access point, and multicast/firewall rules permit
those UDP ports and TCP 5006. A
**Remote Send blocked** status gives the exact missing setup step: choose **USB
+ MIDI** or **MIDI Only**, then select the controller's physical RtMidi input
under **MIDI Hardware**. **Permission disabled** means the receiver checkbox in
step 2 is off. **Version incompatible** means both machines must be updated to
the same compatible NativMix build. AppleMIDI controller traffic remains
available in both cases even though the mirrored mixer is unavailable. **MIDI
Only** also prevents a controller exposing `/dev/ttyACM*` from being mistaken
for an Arduino input.

---

## Installation

→ **[Full Installation Guide](https://github.com/knoellix/NativMix/wiki/EN-Installation)**

Choose the installation path that matches the system:

- **Native packages:** the [`nativmix` AUR package](https://aur.archlinux.org/packages/nativmix)
  and RPM/DEB repositories are maintained upstream by
  [`knoelliX`](https://github.com/knoellix/NativMix) and follow upstream releases.
  They do not include Arthur-D fork features such as those in v1.1.0 unless
  upstream adopts them. For this fork, use its Flatpak release bundle or a
  source/local build.
- **Downloaded Flatpak bundle:** the fork's release assets are the preferred
  portable option, especially on Bazzite and other immutable distributions.
- **AppImage:** the unfinished OBS target was removed. Flatpak is the supported
  portable Linux build for this fork.
- **Developer build:** install from this source tree as described by the
  packaging-specific local build documents; this is not a packaged update channel.

For Bazzite, other immutable distributions, or a portable install, download the
`.flatpak` asset from the matching [fork release](https://github.com/Arthur-D/NativMix/releases), then run:

```bash
flatpak install --user ./io.github.ArthurD.NativMix-v1.1.0.flatpak
```

Use the exact downloaded filename. Reinstall a newer downloaded bundle with the
same command to update it. A single-file GitHub bundle does **not** add a Flatpak
remote, so `flatpak update` cannot discover later releases automatically; download
and install each newer release unless a repository remote is provided in the future.
Flatpak and Windows builds can optionally check the fork's GitHub releases once
per startup. This is disabled by default and GitHub is not contacted until you
enable **Check GitHub for updates** in Settings. Checks only show a release link;
NativMix does not download or execute updates and includes no telemetry. Native
Linux packages continue to use their package manager, so this setting is hidden.
See the [Flatpak installation notes](packaging/FLATPAK.md) for details and local
build instructions.

**Arch Linux / CachyOS:**

```bash
paru -S nativmix
```

[![OBS Build Status](https://build.opensuse.org/projects/home:knoelliX/packages/nativmix/badge.svg)](https://software.opensuse.org/download.html?project=home%3AknoelliX&package=nativmix)

### Flatpak (portable fallback)

The fork's Flatpak (`io.github.ArthurD.NativMix`) bundles RtMidi and supports
PipeWire/PulseAudio, MIDI, and Arduino/USB in the sandbox. A hardware fader
requires host serial-device access (for example `/dev/ttyACM*`). It is not on
Flathub yet. Download the versioned bundle from the
[fork release](https://github.com/Arthur-D/NativMix/releases); installation
and update instructions are in [packaging/FLATPAK.md](packaging/FLATPAK.md).

The bundle does not configure a Flatpak remote, so `flatpak update` cannot
discover newer fork releases. The desktop portal supplies light/dark preference
and Flatpak autostart; native packages retain host Qt themes and native
autostart. Run the fork bundle with `flatpak run io.github.ArthurD.NativMix`.

---

## Documentation

- [Wiki (EN)](https://github.com/knoellix/NativMix/wiki/)
- [Wiki (DE)](https://github.com/knoellix/NativMix/wiki/DE-Home)

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/knoellix/NativMix)

---

## Update History

**Unreleased upstream integrations:** Windows Other Apps, soft-applied new
sessions, appearance, and mute hotkeys; reliable signal shutdown and saved
fader positions.

The local mixer also includes the upstream **A/B crossfader**. Enable it in
Settings, assign strips to A/B from their target menus or the bar labels, and
use a USB fader or the bar's MIDI Learn control (in Edit Channels mode).
Crossfader gains do not change saved base fader levels. The fork retains its
responsive layout and side-column controls. Crossfader editing is local-only;
it is not part of the receiver-authoritative remote mixer protocol.
Duplicate controls for the same audio target use the lowest-index control's
A/B gain, matching the fork's deterministic shared-target ownership.

**Upstream release history (not fork release versions):**

**v1.1.3**

- Fix: Discord as WEBRTC VoiceEngine / Chromium still maps via `~/.config/discord` path hints (#40)
- Refactor: clearer app-name resolver (path fragments, generic PA names)
- UX: equal margins / mode-visible min-width; Compact size lock; Settings → MIDI edit controls

**v1.1.2**

- UX: A/B channel names on the bar, Learn button, Targets Send to A/B; Settings scroll/layout polish
- Fix: Master Output populate; MIDI CC drain; hybrid profile spam; crossfader persist/sync without UI churn

**v1.1.1**

- Feat: A/B crossfader (base×gain, USB Targets control, MIDI Learn on bar) (#37)
- UX: **+ App** → **Targets** (Apps + Hardware + USB crossfader control)
- Fix: labels via profile `save_current` (#38); MIDI trailing CC flush + master echo suppress (#39)

**v1.1.0**

**v1.1.0 - Arthur-D fork release**

- Flatpak/Bazzite and native PipeWire support with live routing ownership
- Shared app, hardware, System Master, and Other Apps controls
- Stable profile/MIDI reconciliation, feedback, and channel preservation
- V-Sink reconciliation, late-stream restoration, portal autostart, adaptive theme, and opt-in updates

→ [Full changelog](CHANGELOG.md)

---

## License

GPL-3.0 – see [LICENSE](LICENSE) for details.

### Update and run a local checkout (Bazzite/Linux)

Run `./packaging/update-nativmix.sh` directly from Bash or fish (do not source it).
The executable locates its own checkout, so the repository can live anywhere.
It requires Git, Bash, Python 3, Flatpak, `flock`, and GNU coreutils, plus
`org.flatpak.Builder` (`flatpak install flathub org.flatpak.Builder`).
The checkout must be on `main`, with `origin` pointing to the intended fork.

The updater fetches `origin/main`, saves local source changes and new non-ignored
files in a local commit, and merges the fetched branch. It never pushes changes.
It then builds and installs the user Flatpak `io.github.ArthurD.NativMix` and
restarts the app. Every run rebuilds/packages, even when Git is already up to
date; cached build steps can be reused. Bundle creation can take several minutes
without output. Build failures leave the running app alone.

A temporary root-level manifest keeps local sources accessible to sandboxed
Flatpak Builder without modifying the tracked manifest. Logs are written to
`${XDG_STATE_HOME:-$HOME/.local/state}/nativmix/gui.log`.
For a launcher outside the repository, execute the script by its full path;
pass `--help` for a summary.
