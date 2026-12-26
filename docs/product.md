# Product

## What it is

A home player: the Mac serves video, a TV (LG webOS or Samsung Tizen) watches it in its browser. There is one user, sometimes the family. The network is a home network.

## What problem it solves

AirPlay and mirroring work in real time: on Wi-Fi the video stutters and breaks up. hplayer serves a plain MP4 over HTTP with Range, and the TV downloads ahead and buffers. The Wi-Fi dropped for a second, and playback was not interrupted.

## Principles

1. **Install nothing.** Python standard library only, everything lives in the project folder (`./hplayer`, `state/`, `inputs/`). Download the folder and run it.
2. **Watch with the remote, not the laptop.** Everything you need while watching is done with the TV remote. The Mac is for setup and for adding to the library.
3. **Watch right away.** A video being downloaded appears in the library as soon as the first megabytes arrive, and plays while the rest downloads. A series episode does not have to be downloaded in advance.
4. **Do not touch the user's files.** Problem MP4s (a huge `moov`, 11 audio tracks) are fixed on the fly in the served stream, not on disk.
5. **Clean up after yourself, but only your own.** Auto-deletion only touches episodes downloaded by the extension: they can be downloaded again. Files the user put there are never deleted by themselves: only when the user deletes them, on the Mac or on the TV, and from the TV they can be brought back for 3 days.

## What we deliberately do not do

- Re-encoding (ffmpeg at runtime). If the TV does not support the format, the README suggests an ffmpeg command, but the server itself re-encodes nothing.
- Accounts, passwords, access from the internet. This is a server for a home network.
- DRM circumvention. The extension only catches plain MP4 and HLS cut from MP4.
- A "Skip intro" button and automatic intro skipping. The user declined: not needed.
- "Are you still watching?" (a pause after several episodes in a row with no button presses). The user declined: it is annoying.

## Content and responsibility

- **hplayer is a home player and ships no way to get content.** No catalogue, no search, no code for any particular site: source modules are local and the user's own (see sources.md). The README carries a disclaimer that piracy and unlicensed content are condemned and that the user is responsible for what they play. Why: the tool is for watching your own media at home, and the public repository must not be (or look like) a tool aimed at any service.
