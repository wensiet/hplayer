# hplayer TV app (Samsung Tizen)

A thin wrapper for a Samsung TV that `./hplayer tv` cannot hand a URL to (newer models bring the
browser up but ignore the address). The app opens the hplayer player page full-screen, so there is
no browser chrome, no pointer, and the remote keys reach the page.

This is per-TV: a Tizen package is signed against one TV's device id (DUID), so each Samsung owner
builds and installs their own. It needs Tizen Studio (installed in `~/tizen-studio`) and a one-time
Samsung developer certificate. An LG TV is told the URL directly; its own app (for arrow keys that reach the page) is in [webos/](webos/) and is installed with `./hplayer tv install-app` (see the main README).

## One-time setup

1. **Developer mode on the TV.** Apps screen → type `12345` on the remote → Developer mode On → enter
   this Mac's IP → restart the TV for real: hold the power button until the logo shows (switching it off
   with the remote only puts it to sleep, and the install port stays closed).
2. **Certificate.** Open Certificate Manager
   (`~/tizen-studio/tools/certificate-manager/certificate-manager.app`), create a Samsung **TV**
   profile: a new author certificate (signs in with a Samsung account) and a distributor certificate
   with the TV's **DUID**. The DUID is on the TV at Menu → Support → Contact Samsung → Unique Device ID,
   or `sdb connect <TV-IP>:26101` then `sdb devices`.

## Build and install

    ./build-wgt.sh http://<Mac-IP>:<port>/ <certificate-profile-name>

Then run the install line it prints. The app appears on the TV as "hplayer", and from then on
`./hplayer tv` and "▶ On TV" start it instead of the browser.

Rebuild and reinstall only when the server's address or port changes. Keep the TV's IP (and the Mac's)
fixed in the router so the baked-in URL stays valid.
