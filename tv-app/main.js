// The whole app: show the hplayer player page. It says on screen what it is doing, so a dark
// screen is never a mystery, and falls back to a frame when the TV refuses to navigate away.
(function () {
  var url = document.querySelector('meta[name="hplayer"]').content;
  var log = document.getElementById("log");
  function say(text) { log.textContent += text + "\n"; }
  window.onerror = function (message) { say("error: " + message); };

  function frame() {
    say("still here: the TV did not navigate, showing the player in a frame");
    var f = document.createElement("iframe");
    f.src = url;
    f.style.cssText = "position:fixed;top:0;left:0;width:100%;height:100%;border:0;background:#0d0f12";
    f.onload = function () { try { f.contentWindow.focus(); } catch (e) { say("frame focus: " + e.message); } };
    document.body.appendChild(f);
  }

  function open() {
    say("opening the player");
    setTimeout(frame, 6000);
    location.replace(url);
  }

  say("hplayer: " + url);
  // Arrows, OK and Back reach an app by themselves; every other remote key has to be asked for.
  var keys = ["MediaPlayPause", "MediaPlay", "MediaPause", "MediaStop", "MediaRewind", "MediaFastForward",
    "MediaTrackPrevious", "MediaTrackNext", "ChannelUp", "ChannelDown", "ColorF0Red", "ColorF1Green", "ColorF2Yellow"];
  for (var i = 0; i < keys.length; i++) {
    try { tizen.tvinputdevice.registerKey(keys[i]); } catch (e) { say("remote key " + keys[i] + ": " + e.message); }
  }
  var x = new XMLHttpRequest();
  x.open("GET", url + "api/remote/poll", true);
  x.timeout = 8000;
  x.onload = function () { say("the server answers: HTTP " + x.status); open(); };
  x.onerror = function () { say("no answer from the server (not reachable from the TV, or the request was blocked)"); open(); };
  x.ontimeout = function () { say("no answer from the server in 8 s"); open(); };
  x.send();
})();
