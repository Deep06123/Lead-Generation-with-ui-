// Fragment poller + lead detail modal. Same pattern as HTMX — the server
// renders the HTML, the client swaps it in — without the CDN dependency.
(function () {
  const INTERVAL = 2000;
  const dialog = document.getElementById("detail");
  const detailBody = document.getElementById("detail-body");

  // -- polling ------------------------------------------------------------

  // Last markup each target was given. Compared against the next response
  // rather than against el.innerHTML, which the browser re-serialises and so
  // never matches the server's bytes.
  const lastHtml = new WeakMap();

  function refresh(el) {
    return fetch(el.dataset.poll, { headers: { "X-Requested-With": "poll" } })
      .then((r) => (r.ok ? r.text() : null))
      .then((html) => {
        if (html === null) return;
        // Swapping in identical HTML restarts every CSS animation inside it,
        // so the scrape spinner would jump back to the top on every poll.
        if (lastHtml.get(el) === html) return;
        lastHtml.set(el, html);
        el.innerHTML = html;
      })
      .catch(() => {});
  }

  function finished() {
    const status = document.querySelector("[data-status]");
    return status && ["complete", "error"].includes(status.dataset.status);
  }

  // Token counter in the header. Refreshed alongside the run, and on a slow
  // tick elsewhere so the number is current without polling hard when idle.
  const usageEl = document.querySelector("[data-usage]");

  function refreshUsage() {
    if (!usageEl) return Promise.resolve();
    return fetch(usageEl.dataset.usage)
      .then((r) => (r.ok ? r.text() : null))
      .then((html) => {
        if (html !== null) usageEl.innerHTML = html;
      })
      .catch(() => {});
  }
  refreshUsage();

  const targets = Array.from(document.querySelectorAll("[data-poll]"));
  if (targets.length) {
    const timer = setInterval(() => {
      // Never re-render underneath an open editor — it would discard typing.
      if (dialog && dialog.open) return;
      Promise.all([...targets.map(refresh), refreshUsage()]).then(() => {
        if (finished()) clearInterval(timer);
      });
    }, INTERVAL);
  } else if (usageEl) {
    setInterval(refreshUsage, 15000);
  }

  // -- scraper download ---------------------------------------------------
  // Its own poller rather than a [data-poll] target: this one has to stop
  // when the download finishes, and the home page has no run to watch.

  const scraperBox = document.getElementById("scraper-setup");

  function watchScraper() {
    if (!scraperBox || !scraperBox.querySelector("[data-scraper-poll]")) return;
    const url = scraperBox.querySelector("[data-scraper-poll]").dataset.scraperPoll;
    const timer = setInterval(() => {
      fetch(url)
        .then((r) => (r.ok ? r.text() : null))
        .then((html) => {
          if (html === null) return;
          scraperBox.innerHTML = html;
          if (!scraperBox.querySelector("[data-scraper-poll]")) clearInterval(timer);
        })
        .catch(() => clearInterval(timer));
    }, INTERVAL);
  }
  watchScraper();

  // -- detail modal -------------------------------------------------------

  function openDetail(url) {
    detailBody.innerHTML = "<p class='muted'>Loading…</p>";
    dialog.showModal();
    fetch(url)
      .then((r) => r.text())
      .then((html) => {
        detailBody.innerHTML = html;
        const subject = detailBody.querySelector("input[name=subject]");
        if (subject) subject.focus();
      })
      .catch(() => {
        detailBody.innerHTML = "<p class='err'>Could not load this lead.</p>";
      });
  }

  function closeDetail() {
    if (dialog && dialog.open) dialog.close();
  }

  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-open]");
    if (opener && !opener.disabled) {
      openDetail(opener.dataset.open);
      return;
    }
    if (event.target.closest("[data-close-modal]")) closeDetail();
    // Click on the backdrop (the dialog element itself, not its content).
    if (dialog && event.target === dialog) closeDetail();
  });

  // -- saving an edited email ---------------------------------------------

  document.addEventListener("submit", (event) => {
    const form = event.target;

    // Deleting a file is irreversible, so make the user say yes first.
    const message = form.dataset && form.dataset.confirm;
    if (message && !window.confirm(message)) {
      event.preventDefault();
      return;
    }

    if (!(form.dataset && "detailForm" in form.dataset)) return;
    event.preventDefault();

    const button = form.querySelector("button[type=submit]");
    const original = button ? button.textContent : "";
    if (button) {
      button.disabled = true;
      button.textContent = "Saving…";
    }

    fetch(form.action, { method: "POST", body: new FormData(form) })
      .then((r) => r.text())
      .then((html) => {
        detailBody.innerHTML = html;
        // Reflect the new "edited" tag on the grid behind the modal.
        const rows = document.getElementById("rows");
        if (rows) refresh(rows);
      })
      .catch(() => {
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
        alert("Could not save. Check that the server is still running.");
      });
  });

  // -- keeping a lead ------------------------------------------------------
  // The Save button posts without leaving the page: the server returns the
  // button in its new state, and tells us the new shortlist total so the
  // nav badge can follow without a second request.

  function setSavedBadge(count) {
    const badge = document.getElementById("saved-count");
    if (!badge) return;
    badge.innerHTML = Number(count) > 0 ? `<span class="navcount">${count}</span>` : "";
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form.dataset && "saveForm" in form.dataset)) return;
    event.preventDefault();

    const button = form.querySelector("button");
    if (button) button.disabled = true;

    fetch(form.action, { method: "POST", body: new FormData(form) })
      .then((r) => (r.ok ? r.text() : null))
      .then((html) => {
        if (html === null) throw new Error("rejected");
        const cell = form.parentElement;
        form.outerHTML = html;
        const fresh = cell.querySelector("[data-save-form]");
        if (fresh) setSavedBadge(fresh.dataset.savedCount);
      })
      .catch(() => {
        if (button) button.disabled = false;
        alert("Could not save that lead. Check that the server is still running.");
      });
  });

  // -- small niceties ------------------------------------------------------

  document.addEventListener("input", (event) => {
    if (!event.target.matches("[data-body]")) return;
    const counter = document.querySelector("[data-wordcount]");
    if (!counter) return;
    const words = event.target.value.trim().split(/\s+/).filter(Boolean).length;
    counter.textContent = `${words} words`;
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest(".copy-email");
    if (!button) return;
    const form = button.closest("form");
    const subject = form.querySelector("input[name=subject]").value;
    const body = form.querySelector("textarea[name=body]").value;
    navigator.clipboard.writeText(`Subject: ${subject}\n\n${body}`).then(() => {
      button.textContent = "copied";
      setTimeout(() => (button.textContent = "Copy email"), 1200);
    });
  });

  // Copy buttons are re-rendered on every poll, so delegate from the document.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-copy]");
    if (!button) return;
    navigator.clipboard.writeText(button.dataset.copy).then(() => {
      const original = button.textContent;
      button.textContent = "copied";
      setTimeout(() => {
        button.textContent = original;
      }, 1200);
    });
  });

  // Show the chosen filename(s) on the upload form.
  const input = document.getElementById("file");
  const label = document.querySelector("[data-filename]");
  if (input && label) {
    input.addEventListener("change", () => {
      const names = Array.from(input.files).map((f) => f.name);
      if (!names.length) label.textContent = "No file selected";
      else if (names.length <= 3) label.textContent = names.join(", ");
      else label.textContent = `${names.length} files selected`;
    });
  }

  // Select-all for the input/ folder list.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-pick-all]");
    if (!button) return;
    const boxes = Array.from(button.closest("form").querySelectorAll(".pick"));
    const turningOn = boxes.some((b) => !b.checked);
    boxes.forEach((b) => (b.checked = turningOn));
    button.textContent = turningOn ? "Clear selection" : "Select all";
  });
})();
