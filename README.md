# Telegram Desktop — No Stories

Personal Windows x64 fork of Telegram Desktop, based on upstream **v7.5.1**.
It keeps messaging available while reducing visual distractions and allowing
selected chats to stay quiet.

## What this fork changes

- **No Stories:** hides the story strip, rings, profile sections and entry points.
  Forwarded or shared stories become a non-interactive placeholder; story links
  do not produce a story preview or open the story viewer. Ordinary messages,
  attachments and live broadcasts remain available.
- **No birthday setup reminder:** hides the prompt to add your own birthday.
  Other people's birthdays and normal profile editing remain available.
- **No Windows unread indicators:** removes unread numbers, muted grey badges
  and the monochrome dot from the tray and taskbar. Tray tooltips, window titles
  and active-chat taskbar labels also omit unread counts.
- **Still emoji beside names:** name emoji and emoji-status decorations use a
  static first frame. Emoji, stickers and reactions inside messages retain their
  normal animations.
- **No recording controls:** removes the microphone and round-video buttons from
  empty composers and disables their recording shortcuts. Text sending, editing,
  scheduling, attachments and playback of received voice messages remain.
- **Stable contact avatars:** other ordinary people show initials unless you set
  a personal contact photo. Your chosen picture remains static and syncs through
  Telegram. Deleting it returns to initials. Original profile photos, galleries
  and avatar click-to-open are hidden for these contacts. Your own avatar, bots,
  groups, channels and service icons keep their existing behavior; photos in
  messages still open normally.
- **Strict mute:** an optional local setting for a private chat or whole group,
  with confirmation both when enabling and disabling it.
  It suppresses that chat's notifications, sounds, attention badges, mentions,
  reaction alerts and incoming-call popups/ringing. Calls are not automatically
  declined. Its unread messages do not contribute to displayed chat, folder or
  account counters, and incoming activity does not move its anchored position in
  the chat list. A small static lock-and-mute mark appears beside the name or
  over the avatar in the icon-only list, even when Telegram's optional ordinary
  mute icon is disabled.

- **Signed in-app updates:** checks this fork's published Windows x64 builds,
  downloads updates in the background and installs them when you press Update.
  Each fork build has its own number, including fixes within the same Telegram
  version. Packages are authenticated with this fork's pinned update key.

Strict mute is stored separately for each account on this device; it does not
change server mute settings, read receipts or another client's behavior. Messages
remain available when you open the chat. Turning strict mute off restores the
actual unread counts and normal sorting without replaying old alerts. Ordinary
chat counters and notifications retain their normal behavior outside strict mute.
If Telegram has not yet supplied enough data to exclude a strict-muted chat from
the archive total, the unresolved archive badge stays hidden until it can be
computed accurately; unrelated chats keep their own counters.

## Installation and updates

Use this fork's portable ZIP or installer. They keep account data in a separate
`TelegramForcePortable` directory, independently of an official Telegram install.
Do not install over the official client or import its session files.

Install the first bootstrap version manually. Compatible published fork updates
are available through the client's Update button; ordinary startup and settings
restarts leave a pending update untouched. Program files are replaced while
`TelegramForcePortable` and local settings stay in place. Manual installation
into the same fork directory remains available for recovery.

**Moving from 7.4.1 to 7.5.1 requires one manual bootstrap.** Published builds
B21011/B27011 reject the new widget helper before the updated Updater can run.
Close the fork through its tray icon and install into the existing fork directory
without uninstalling, or replace all portable program files, including modules.
Preserve the existing `TelegramForcePortable` directory. See
[the migration instructions](docs/auto-updates.md#moving-from-741-to-751).

Update packages and their discovery feed carry this fork's **Ed25519 signatures**.
Windows executables and installers remain **unsigned by Authenticode**. Official
Telegram update channels are excluded from this fork's updater. Production builds
require your own Telegram API credentials. See [update publication and recovery](docs/auto-updates.md).

Updates are prepared in a `codex/candidate/` branch. Windows validation checks
the actual changed sources, and release publication requires a successful
push-triggered run bound to that exact commit and release baseline. Changes
limited to Watch files or Markdown documentation use Linux regression checks;
they do not start a Windows runner or create client packages. Native, build,
CI-policy and unknown changes retain the compiler checks.

Daily upstream release monitoring runs in GitHub Actions and sends important
update notices through Pushover. GitHub release and security-advisory requests
use the workflow's automatic token, avoiding shared-IP anonymous API limits; no
personal GitHub token is needed. Equivalent stable labels such as `7.4` and
`7.4.0` are matched without changing notification identities. See
[monitor setup and recovery](docs/release-watch.md). Important stable releases
can also enter [automatic candidate preparation and verification](docs/automatic-preparation.md),
with a 48-hour ordinary-release cooldown. Publication requires an explicit owner
confirmation; successful verification does not publish or install a release.

See [build, packaging and verification instructions](docs/building-no-stories.md).
The feature list describes the intended behavior; a compiler pass alone does not
establish interactive acceptance of a new build.

The original project's documentation follows. Its download links are official
upstream builds and do not contain this fork's changes.

---

# [Telegram Desktop][telegram_desktop] – Official Messenger

This is the complete source code and the build instructions for the official [Telegram][telegram] messenger desktop client, based on the [Telegram API][telegram_api] and the [MTProto][telegram_proto] secure protocol.

[![Version](https://badge.fury.io/gh/telegramdesktop%2Ftdesktop.svg)](https://github.com/telegramdesktop/tdesktop/releases)
[![Build Status](https://github.com/telegramdesktop/tdesktop/workflows/Windows./badge.svg)](https://github.com/telegramdesktop/tdesktop/actions)
[![Build Status](https://github.com/telegramdesktop/tdesktop/workflows/MacOS./badge.svg)](https://github.com/telegramdesktop/tdesktop/actions)
[![Build Status](https://github.com/telegramdesktop/tdesktop/workflows/Linux./badge.svg)](https://github.com/telegramdesktop/tdesktop/actions)
[![Built with Depot](https://img.shields.io/badge/Built%20with-Depot.dev-46A75A)](https://depot.dev)

[![Preview of Telegram Desktop][preview_image]][preview_image_url]

The source code is published under GPLv3 with OpenSSL exception, the license is available [here][license].

## Supported systems

The latest version is available for

* [Windows 7 and above (64 bit)](https://telegram.org/dl/desktop/win64) ([portable](https://telegram.org/dl/desktop/win64_portable))
* [Windows 7 and above (32 bit)](https://telegram.org/dl/desktop/win) ([portable](https://telegram.org/dl/desktop/win_portable))
* [macOS 10.13 and above](https://telegram.org/dl/desktop/mac)
* [Linux static build for 64 bit](https://telegram.org/dl/desktop/linux)
* [Snap](https://snapcraft.io/telegram-desktop)
* [Flatpak](https://flathub.org/apps/details/org.telegram.desktop)

## Old system versions

Version **4.9.9** was the last that supports older systems

* [macOS 10.12](https://github.com/telegramdesktop/tdesktop/releases/tag/v4.9.9)
* [Linux with glibc < 2.28 static build](https://github.com/telegramdesktop/tdesktop/releases/tag/v4.9.9)

Version **2.4.4** was the last that supports older systems

* [OS X 10.10 and 10.11](https://updates.tdesktop.com/tosx/tsetup-osx.2.4.4.dmg)
* [Linux static build for 32 bit](https://updates.tdesktop.com/tlinux32/tsetup32.2.4.4.tar.xz)

Version **1.8.15** was the last that supports older systems

* [Windows XP and Vista](https://updates.tdesktop.com/tsetup/tsetup.1.8.15.exe) ([portable](https://updates.tdesktop.com/tsetup/tportable.1.8.15.zip))
* [OS X 10.8 and 10.9](https://updates.tdesktop.com/tmac/tsetup.1.8.15.dmg)
* [OS X 10.6 and 10.7](https://updates.tdesktop.com/tmac32/tsetup32.1.8.15.dmg)

## Third-party

* Qt 6 ([LGPL](http://doc.qt.io/qt-6/lgpl.html)) slightly patched
* OpenSSL 3.2.1 ([Apache License 2.0](https://openssl-library.org/source/license/apache-license-2.0.txt))
* WebRTC ([New BSD License](https://github.com/desktop-app/tg_owt/blob/master/LICENSE))
* zlib ([zlib License](http://www.zlib.net/zlib_license.html))
* LZMA SDK 9.20 ([public domain](http://www.7-zip.org/sdk.html))
* liblzma ([public domain](http://tukaani.org/xz/))
* Google Breakpad ([License](https://chromium.googlesource.com/breakpad/breakpad/+/master/LICENSE))
* Google Crashpad ([Apache License 2.0](https://chromium.googlesource.com/crashpad/crashpad/+/master/LICENSE))
* GYP ([BSD License](https://github.com/bnoordhuis/gyp/blob/master/LICENSE))
* Ninja ([Apache License 2.0](https://github.com/ninja-build/ninja/blob/master/COPYING))
* OpenAL Soft ([LGPL](https://github.com/kcat/openal-soft/blob/master/COPYING))
* Opus codec ([BSD License](http://www.opus-codec.org/license/))
* FFmpeg ([LGPL](https://www.ffmpeg.org/legal.html))
* Guideline Support Library ([MIT License](https://github.com/Microsoft/GSL/blob/master/LICENSE))
* Range-v3 ([Boost License](https://github.com/ericniebler/range-v3/blob/master/LICENSE.txt))
* Open Sans font ([Apache License 2.0](http://www.apache.org/licenses/LICENSE-2.0.html))
* Vazirmatn font ([SIL Open Font License 1.1](https://github.com/rastikerdar/vazirmatn/blob/master/OFL.txt))
* Emoji alpha codes ([MIT License](https://github.com/emojione/emojione/blob/master/extras/alpha-codes/LICENSE.md))
* xxHash ([BSD License](https://github.com/Cyan4973/xxHash/blob/dev/LICENSE))
* QR Code generator ([MIT License](https://github.com/nayuki/QR-Code-generator#license))
* CMake ([New BSD License](https://github.com/Kitware/CMake/blob/master/Copyright.txt))
* Hunspell ([LGPL](https://github.com/hunspell/hunspell/blob/master/COPYING.LESSER))
* zxcvbn-c ([MIT License](https://github.com/tsyrogit/zxcvbn-c/blob/master/LICENSE.txt))
* twidget ([BSD 3-Clause License](https://github.com/TelegramMessenger/twidget/blob/main/LICENSE))
* litehtml ([BSD 3-Clause License](https://github.com/litehtml/litehtml/blob/master/LICENSE))
* Gumbo ([Apache License 2.0](https://github.com/google/gumbo-parser/blob/master/COPYING))
* Nova ([Mozilla Public License 2.0](https://github.com/trynova/nova/blob/main/LICENSE.md))
* FrequencyWords by Hermit Dave ([Creative Commons Attribution-ShareAlike 4.0](https://creativecommons.org/licenses/by-sa/4.0/))

## Build instructions

* [Windows][win]
* [macOS][mac]
* [GNU/Linux using Docker][linux]

[//]: # (LINKS)
[telegram]: https://telegram.org
[telegram_desktop]: https://desktop.telegram.org
[telegram_api]: https://core.telegram.org
[telegram_proto]: https://core.telegram.org/mtproto
[license]: LICENSE
[win]: docs/building-win.md
[mac]: docs/building-mac.md
[linux]: docs/building-linux.md
[preview_image]: https://github.com/telegramdesktop/tdesktop/blob/dev/docs/assets/preview.png "Preview of Telegram Desktop"
[preview_image_url]: https://raw.githubusercontent.com/telegramdesktop/tdesktop/dev/docs/assets/preview.png

## Thanks to

<a href="https://depot.dev">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://depot.dev/assets/brand/1693758816/depot-logo-horizontal-on-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="https://depot.dev/assets/brand/1693758816/depot-logo-horizontal-on-light.svg">
    <img alt="Depot" src="https://depot.dev/assets/brand/1693758816/depot-logo-horizontal-on-light.svg" width="150">
  </picture>
</a>

CI infrastructure sponsored by [Depot](https://depot.dev) — fast GitHub Actions runners.

