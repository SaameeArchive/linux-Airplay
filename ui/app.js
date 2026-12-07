(() => {
  const send = (type, payload = {}) => {
    if (window.webkit?.messageHandlers?.bridge) {
      window.webkit.messageHandlers.bridge.postMessage(JSON.stringify({ type, ...payload }));
    }
  };

  const $ = (id) => document.getElementById(id);

  const fmtTime = (ms) => {
    const totalSec = Math.max(0, Math.floor(ms / 1000));
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    const s = totalSec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  };

  let state = {
    connected: false,
    device: "Checking…",
    title: "No iPhone Connected",
    eyebrow: "Connect via Bluetooth or AirPlay",
    playing: false,
    position: 0,
    duration: 0,
    volume: null,
    muted: false,
    scrubbingText: "",
  };

  let media = {
    artworkUri: "",
    cues: [],
    plainText: "",
    cuesSource: "",
    chapters: [],
    description: "",
    upNext: [],
  };

  let showRemaining = false;
  let panelOpen = false;
  let activeTab = "subs";
  let draggingSeek = false;
  let activeCueIdx = -1;
  let cueNodes = [];

  // Volume Popover
  $("volBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    $("volPopover").classList.toggle("open");
  });
  document.addEventListener("click", (e) => {
    if (!$("volPopover").contains(e.target) && e.target !== $("volBtn")) {
      $("volPopover").classList.remove("open");
    }
  });

  $("muteBtn").addEventListener("click", () => send("toggle_mute"));
  $("volRange").addEventListener("input", (e) => {
    const val = Number(e.target.value);
    $("volText").textContent = `${val}%`;
    send("set_volume", { value: val });
  });

  // Panel & Island toggles
  $("panelBtn").addEventListener("click", () => {
    panelOpen = !panelOpen;
    $("panelBtn").classList.toggle("active", panelOpen);
    $("infoPanel").classList.toggle("open", panelOpen);
    send("toggle_panel", { open: panelOpen });
  });
  $("islandBtn").addEventListener("click", () => send("enter_island"));
  $("airplayBtn").addEventListener("click", () => send("toggle_airplay"));
  $("pipBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    send("enter_pip");
  });

  // Tabs
  const selectTab = (tab) => {
    activeTab = tab;
    $("tabSubsBtn").classList.toggle("active", tab === "subs");
    $("tabNotesBtn").classList.toggle("active", tab === "notes");
    $("tabSubs").style.display = tab === "subs" ? "block" : "none";
    $("tabNotes").style.display = tab === "notes" ? "block" : "none";
  };
  $("tabSubsBtn").addEventListener("click", () => selectTab("subs"));
  $("tabNotesBtn").addEventListener("click", () => selectTab("notes"));

  // Transport controls
  $("playBtn").addEventListener("click", () => send("play_pause"));

  const attachHold = (el, holdMethod, clickMethod) => {
    let timer = null;
    let holding = false;
    let active = false;

    el.addEventListener("mousedown", (e) => {
      if (el.disabled) return;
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
  attachHold($("rwBtn"), "Rewind", "Previous");
  attachHold($("ffBtn"), "FastForward", "Next");

  // Time toggle
  $("totalBtn").addEventListener("click", () => {
    showRemaining = !showRemaining;
    renderTimes(state.position, state.duration);
  });

  // Custom Seekbar
  const seekFromClientX = (clientX) => {
    const rect = $("seekTrack").getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    const targetMs = Math.round(frac * state.duration);
    renderProgress(targetMs, state.duration);
    renderTimes(targetMs, state.duration);
    return targetMs;
  };

  $("seekTrack").addEventListener("mousedown", (e) => {
    if (!state.connected || state.duration <= 0) return;
    draggingSeek = true;
    seekFromClientX(e.clientX);
  });

  window.addEventListener("mousemove", (e) => {
    if (!draggingSeek) return;
    seekFromClientX(e.clientX);
  });

  window.addEventListener("mouseup", (e) => {
    if (!draggingSeek) return;
    draggingSeek = false;
    const targetMs = seekFromClientX(e.clientX);
    send("seek_to", { ms: targetMs });
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    if (e.code === "Space") {
      e.preventDefault();
      if (state.connected) send("play_pause");
    } else if (e.code === "ArrowLeft") {
      if (state.connected) send("action", { method: "Previous" });
    } else if (e.code === "ArrowRight") {
      if (state.connected) send("action", { method: "Next" });
    } else if (e.code === "KeyL") {
      $("panelBtn").click();
    } else if (e.code === "KeyI") {
      send("enter_island");
    } else if (e.code === "KeyP") {
      send("enter_pip");
    } else if (e.code === "KeyM") {
      send("toggle_mute");
    }
  });

  const renderTimes = (pos, dur) => {
    $("elapsedLabel").textContent = fmtTime(pos);
    if (showRemaining && dur > 0) {
      $("totalBtn").textContent = `-${fmtTime(Math.max(0, dur - pos))}`;
    } else {
      $("totalBtn").textContent = fmtTime(dur);
    }
  };

  const renderProgress = (pos, dur) => {
    const pct = dur > 0 ? Math.max(0, Math.min(100, (pos / dur) * 100)) : 0;
    $("seekFill").style.width = `${pct}%`;
    $("seekThumb").style.left = `${pct}%`;
  };

  const syncCue = (pos) => {
    const cues = media.cues || [];
    if (!cues.length) {
      $("liveCuePill").classList.remove("visible");
      return;
    }
    let idx = -1;
    for (let i = 0; i < cues.length; i++) {
      if (cues[i].startMs <= pos) idx = i;
      else break;
    }
    if (idx >= 0 && pos > cues[idx].endMs + 8000) idx = -1;
    if (idx === activeCueIdx) return;

    if (activeCueIdx >= 0 && cueNodes[activeCueIdx]) {
      cueNodes[activeCueIdx].classList.remove("active");
    }
    activeCueIdx = idx;
    if (idx >= 0 && cueNodes[idx]) {
      cueNodes[idx].classList.add("active");
      $("liveCuePill").textContent = cues[idx].text;
      $("liveCuePill").classList.add("visible");
      if (panelOpen && activeTab === "subs") {
        cueNodes[idx].scrollIntoView({ behavior: "smooth", block: "center" });
      }
    } else {
      $("liveCuePill").classList.remove("visible");
    }
  };

  window.updateState = (next) => {
    state = { ...state, ...next };

    $("connPill").classList.toggle("connected", state.connected);
    $("connLabel").textContent = state.connected ? state.device : "Disconnected";

    const apBtn = $("airplayBtn");
    if (apBtn) {
      apBtn.classList.toggle("active", state.airplayStatus === "ready" || state.airplayStatus === "streaming");
      apBtn.classList.toggle("airplay-streaming", state.airplayStatus === "streaming");
      if (state.airplayStatus === "missing") {
        apBtn.title = "UxPlay not installed — run: sudo apt install -y uxplay";
        $("eyebrow").textContent = "Install AirPlay: sudo apt install -y uxplay";
      } else if (state.airplayStatus === "streaming") {
        apBtn.title = "AirPlay Streaming Active (click to stop)";
      } else if (state.airplayStatus === "ready") {
        apBtn.title = "AirPlay Ready as 'Linux AirPlay' (click to stop)";
      } else {
        apBtn.title = "Start AirPlay Video Receiver";
      }
    }

    const vid = $("airplayVideo");
    const artBox = $("artBox");
    if (state.airplayVideoActive && state.airplayStreamUrl) {
      if (vid.dataset.activeUrl !== state.airplayStreamUrl) {
        vid.dataset.activeUrl = state.airplayStreamUrl;
        vid.src = state.airplayStreamUrl;
      }
      artBox.classList.add("is-video");
    } else {
      if (vid.dataset.activeUrl) {
        vid.dataset.activeUrl = "";
        vid.removeAttribute("src");
      }
      artBox.classList.remove("is-video");
    }

    if (state.airplayStatus !== "missing") {
      $("eyebrow").textContent = state.eyebrow;
    }
    $("epTitle").textContent = state.title;

    const disabled = !state.connected;
    $("playBtn").disabled = disabled;
    $("rwBtn").disabled = disabled;
    $("ffBtn").disabled = disabled;
    $("seekTrack").classList.toggle("disabled", disabled || state.duration <= 0);

    $("playIcon").innerHTML = state.playing
      ? '<rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect>'
      : '<polygon points="6 4 20 12 6 20 6 4"></polygon>';

    if (state.scrubbingText) {
      $("scrubBadge").textContent = state.scrubbingText;
      $("scrubBadge").classList.add("visible");
    } else {
      $("scrubBadge").classList.remove("visible");
    }

    if (!draggingSeek) {
      renderProgress(state.position, state.duration);
      renderTimes(state.position, state.duration);
      syncCue(state.position);
    }

    if (state.volume !== null && state.volume !== undefined) {
      $("volRange").value = Math.min(150, state.volume);
      $("volText").textContent = state.muted ? "Muted" : `${state.volume}%`;
    }
  };

  window.updateMedia = (next) => {
    media = { ...media, ...next };

    // Artwork
    if (media.artworkUri) {
      $("artImg").src = media.artworkUri;
      $("artBox").classList.add("has-art");
    } else {
      $("artImg").removeAttribute("src");
      $("artBox").classList.remove("has-art");
    }

    // Up Next
    const upBox = $("upNextList");
    upBox.innerHTML = "";
    if (!media.upNext || !media.upNext.length) {
      const empty = document.createElement("div");
      empty.className = "up-next-desc";
      empty.textContent = state.connected
        ? "No upcoming items in queue"
        : "Connect & play media to see what's up next";
      upBox.appendChild(empty);
    } else {
      const ep = media.upNext[0];
      const btn = document.createElement("button");
      btn.className = "up-next-item";
      btn.innerHTML = `
        <div class="up-next-icon">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor">
            <polygon points="6 4 20 12 6 20 6 4"></polygon>
          </svg>
        </div>
        <div class="up-next-text">
          <div class="up-next-title"></div>
          <div class="up-next-desc"></div>
        </div>
        ${ep.durationMs > 0 ? `<div class="up-next-dur">${fmtTime(ep.durationMs)}</div>` : ""}
      `;
      btn.querySelector(".up-next-title").textContent = ep.title;
      btn.querySelector(".up-next-desc").textContent = ep.summary || "";
      btn.addEventListener("click", () =>
        ep.itemPath ? send("play_item", { itemPath: ep.itemPath }) : send("action", { method: "Next" })
      );
      upBox.appendChild(btn);
    }

    // Lyrics & Transcript tab
    const subsBox = $("tabSubs");
    subsBox.innerHTML = "";
    cueNodes = [];
    activeCueIdx = -1;

    if (media.cues && media.cues.length) {
      $("sourceCaption").textContent = `${media.cuesSource} • ${media.cues.length} lines`;
      $("sourceCaption").classList.add("visible");
      media.cues.forEach((c) => {
        const row = document.createElement("button");
        row.className = "cue-row";
        row.innerHTML = `<span class="cue-time">${fmtTime(c.startMs)}</span><span class="cue-text"></span>`;
        row.querySelector(".cue-text").textContent = c.text;
        row.addEventListener("click", () => send("seek_to", { ms: c.startMs }));
        subsBox.appendChild(row);
        cueNodes.push(row);
      });
      syncCue(state.position);
      selectTab("subs");
    } else if (media.plainText) {
      $("sourceCaption").textContent = media.cuesSource || "Transcript / Lyrics";
      $("sourceCaption").classList.add("visible");
      const p = document.createElement("div");
      p.className = "notes-body";
      p.textContent = media.plainText;
      subsBox.appendChild(p);
      selectTab("subs");
    } else {
      $("sourceCaption").classList.remove("visible");
      subsBox.innerHTML = `
        <div class="empty-state">
          <div class="empty-title">No Transcript Published</div>
          <div class="empty-desc">
            Shows with Podcasting 2.0 transcripts and songs on LRCLIB sync here automatically.
          </div>
        </div>
      `;
      if (media.description || (media.chapters && media.chapters.length)) {
        selectTab("notes");
      }
    }

    // Show Notes & Chapters tab
    const notesBox = $("tabNotes");
    notesBox.innerHTML = "";
    if (media.chapters && media.chapters.length) {
      const chHead = document.createElement("div");
      chHead.className = "section-heading";
      chHead.textContent = "CHAPTERS";
      notesBox.appendChild(chHead);
      media.chapters.forEach((ch) => {
        const row = document.createElement("button");
        row.className = "cue-row";
        row.innerHTML = `<span class="cue-time">${fmtTime(ch.startMs)}</span><span class="cue-text"></span>`;
        row.querySelector(".cue-text").textContent = ch.title;
        row.addEventListener("click", () => send("seek_to", { ms: ch.startMs }));
        notesBox.appendChild(row);
      });
    }

    const nHead = document.createElement("div");
    nHead.className = "section-heading";
    nHead.style.marginTop = media.chapters?.length ? "14px" : "4px";
    nHead.textContent = "DETAILS & NOTES";
    notesBox.appendChild(nHead);

    const nBody = document.createElement("div");
    nBody.className = "notes-body";
    nBody.textContent = media.description || "No description or show notes available.";
    notesBox.appendChild(nBody);
  };
})();
