(() => {
  const main = document.querySelector("main");
  const status = document.querySelector(".connection");
  const screen = document.querySelector(".screen");
  let pending, stream;

  function apply() {
    if (!pending || main.querySelector(":popover-open")) return;
    const positions = Array.from(main.querySelectorAll(".scroll"), el => el.scrollTop);
    const focus = document.activeElement;
    const key = main.contains(focus) && (focus.getAttribute("href") || focus.getAttribute("popovertarget"));
    main.innerHTML = pending.html;
    main.querySelectorAll(".scroll").forEach((el, i) => { el.scrollTop = positions[i] || 0; });
    if (key) {
      const target = Array.from(main.querySelectorAll("a,button")).find(el =>
        (el.getAttribute("href") || el.getAttribute("popovertarget")) === key);
      target?.focus({preventScroll: true});
    }
    document.querySelector("#updated").textContent = pending.time;
    pending = null;
  }

  function connect() {
    const url = new URL(location.href);
    url.searchParams.set("live", "1");
    stream = new EventSource(url);
    stream.onmessage = event => {
      status.textContent = "● Live";
      pending = JSON.parse(event.data);
      apply();
    };
    stream.onerror = () => {
      status.textContent = "Reconnecting…";
    };
  }

  function disconnect() {
    pending = null;
    stream?.close();
  }

  function visit(url, push = true) {
    if (push) history.pushState(null, "", url);
    main.querySelector(":popover-open")?.hidePopover();
    disconnect();
    status.textContent = "Connecting…";
    connect();
  }

  document.addEventListener("click", event => {
    const link = event.target.closest?.("a[href^='?']");
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    visit(link.href);
  });
  window.addEventListener("popstate", () => visit(location.href, false));
  main.addEventListener("toggle", () => setTimeout(apply), true);

  main.addEventListener("submit", async event => {
    const form = event.target;
    if (form.method !== "post") return;
    event.preventDefault();
    if (form.dataset.sending) return;
    form.dataset.sending = "1";
    const fields = new URLSearchParams(new FormData(form));
    if (event.submitter?.name) fields.set(event.submitter.name, event.submitter.value);
    try {
      const response = await fetch(location.pathname, {method: "POST", body: fields});
      if (!response.ok) throw new Error("Decision could not be saved. Check the request and retry.");
      visit(response.url);
    } catch (error) {
      let message = form.querySelector("[role=alert]");
      if (!message) {
        message = document.createElement("p");
        message.setAttribute("role", "alert");
        form.append(message);
      }
      message.textContent = error.message;
    } finally {
      delete form.dataset.sending;
    }
  });

  screen.hidden = !document.fullscreenEnabled;
  screen.onclick = () => (document.fullscreenElement
    ? document.exitFullscreen()
    : document.documentElement.requestFullscreen()).catch(() => {});
  document.addEventListener("fullscreenchange", () => {
    screen.textContent = document.fullscreenElement ? "Exit full screen" : "Full screen";
  });
  window.addEventListener("pagehide", disconnect);
  window.addEventListener("pageshow", event => { if (event.persisted) connect(); });
  connect();
})();
