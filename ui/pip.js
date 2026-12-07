(() => {
  const send = (type, payload = {}) => {
    if (window.webkit?.messageHandlers?.bridge) {
      window.webkit.messageHandlers.bridge.postMessage(JSON.stringify({ type, ...payload }));
    }
  };

  const $ = (id) => document.getElementById(id);

  $("pipPlay").addEventListener("click", (e) => {
    e.stopPropagation();
    send("play_pause");
  });
  $("pipRestore").addEventListener("click", (e) => {
    e.stopPropagation();
    send("exit_pip", { restore: true });
  });
  $("pipClose").addEventListener("click", (e) => {
    e.stopPropagation();
    send("exit_pip", { restore: false });
  });

  // Corner resize handle
  let resizing = false;
  $("pipResize").addEventListener("mousedown", (e) => {
    e.stopPropagation();
    resizing = true;
    send("pip_resize_start");
  });
  window.addEventListener("mousemove", () => {
    if (resizing) send("pip_resize_step");
  });
  window.addEventListener("mouseup", () => {
    if (resizing) {
      resizing = false;
      send("pip_resize_end");
    }
  });

  window.updatePipState = (st) => {
    $("pipPlayIcon").innerHTML = st.playing
      ? '<rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect>'
      : '<polygon points="6 4 20 12 6 20 6 4"></polygon>';

    const vid = $("pipVideo");
    if (st.airplayVideoActive && st.airplayStreamUrl) {
      if (vid.dataset.activeUrl !== st.airplayStreamUrl) {
        vid.dataset.activeUrl = st.airplayStreamUrl;
        vid.src = st.airplayStreamUrl;
      }
      $("pipShell").classList.add("has-video");
    } else {
      if (vid.dataset.activeUrl) {
        vid.dataset.activeUrl = "";
        vid.removeAttribute("src");
      }
      $("pipShell").classList.remove("has-video");
    }
  };
})();
