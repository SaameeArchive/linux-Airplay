(() => {
  const send = (type, payload = {}) => {
    if (window.webkit?.messageHandlers?.bridge) {
      window.webkit.messageHandlers.bridge.postMessage(JSON.stringify({ type, ...payload }));
    }
  };

  const $ = (id) => document.getElementById(id);
  const CIRCUMFERENCE = 2 * Math.PI * 19.5; // 122.52
  let currentDuration = 0;
  let currentConnected = false;

  const fmtTime = (ms) => {
    const totalSec = Math.max(0, Math.floor(ms / 1000));
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    const s = totalSec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  };

  $("iPlay").addEventListener("click", () => send("play_pause"));
  $("radialWrap").addEventListener("click", (e) => {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    const dx = e.clientX - (rect.left + rect.width / 2);
    const dy = e.clientY - (rect.top + rect.height / 2);
    const dist = Math.hypot(dx, dy);

    if (dist <= 15 || !currentConnected || currentDuration <= 0) {
      send("exit_island");
      return;
    }

    let angle = Math.atan2(dy, dx) + Math.PI / 2;
    if (angle < 0) angle += 2 * Math.PI;
    const ratio = angle / (2 * Math.PI);
    send("seek_to", { ms: Math.round(ratio * currentDuration) });
  });

  const attachHold = (el, holdMethod, clickMethod) => {
    let timer = null;
    let holding = false;
    let active = false;

    el.addEventListener("mousedown", (e) => {
      e.stopPropagation();
      active = true;
      holding = false;
      timer = setTimeout(() => {
        timer = null;
        if (!active) return;
        holding = true;
        send("hold_start", { method: holdMethod });
      }, 260);
    });

    const release = () => {
      if (!active) return;
      active = false;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (holding) {
        holding = false;
        send("hold_stop");
      } else {
        send("action", { method: clickMethod });
      }
    };

    window.addEventListener("mouseup", release);
    el.addEventListener("mouseleave", () => {
      if (holding) release();
      else {
        active = false;
        if (timer) { clearTimeout(timer); timer = null; }
      }
    });
  };
  attachHold($("iRw"), "Rewind", "Previous");
  attachHold($("iFf"), "FastForward", "Next");

  window.setExpanded = (expanded) => {
    $("islandPill").classList.toggle("expanded", !!expanded);
  };

  window.setEdge = (edge) => {
    const root = $("islandRoot");
    root.classList.remove("edge-top", "edge-bottom", "edge-left", "edge-right");
    root.classList.add(`edge-${edge || "top"}`);
  };

  window.updateIslandState = (st) => {
    currentDuration = st.duration || 0;
    currentConnected = !!st.connected;

    const title = st.title || "Linux AirPlay";
    const show = st.artist || "AirPlay";
    const timeStr = fmtTime(st.position || 0);

    $("hTitle").textContent = title;
    $("hSub").textContent = st.connected
      ? (currentDuration > 0 ? `${show} · ${timeStr}` : show)
      : "Disconnected";

    $("vTitle").textContent = title;
    $("vShow").textContent = show;
    $("vTime").textContent = timeStr;

    $("islandAvatar").classList.toggle("spinning", !!st.playing);
    $("iPlayIcon").innerHTML = st.playing
      ? '<rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect>'
      : '<polygon points="6 4 20 12 6 20 6 4"></polygon>';

    const ratio = currentDuration > 0
      ? Math.max(0, Math.min(1, (st.position || 0) / currentDuration))
      : 0;
    const offset = CIRCUMFERENCE * (1 - ratio);
    $("radialProgress").style.strokeDashoffset = offset.toFixed(2);

    if (st.artworkUri) {
      $("islandArt").src = st.artworkUri;
      $("islandAvatar").classList.add("has-art");
    } else {
      $("islandArt").removeAttribute("src");
      $("islandAvatar").classList.remove("has-art");
    }
  };
})();
