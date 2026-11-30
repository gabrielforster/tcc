(() => {
  const targets = window.POSTER_QR || {};
  const MM = 3.7795;

  function fillQr(slot) {
    const key = slot.getAttribute("data-qr");
    const url = targets[key];
    if (!url) {
      slot.remove();
      return;
    }

    const img = slot.querySelector("img");
    img.src = `qr/${key}.svg`;
    img.onerror = () => slot.remove();

    const caption = slot.querySelector(".url");
    if (!caption) return;

    const parts = url.replace(/^https?:\/\//, "").replace(/\/$/, "").split("/");
    parts.forEach((part, i) => {
      if (i) caption.append("/", document.createElement("wbr"));
      caption.append(part);
    });
  }

  // SVG font-size is in user units, so scale it by the element's screen transform.
  function sizePx(el) {
    let size = parseFloat(getComputedStyle(el).fontSize);
    if (el instanceof SVGElement && el.getScreenCTM) {
      const m = el.getScreenCTM();
      size *= Math.hypot(m.a, m.b);
    }
    return size;
  }

  function smallestText() {
    let min = Infinity;
    let at = "";

    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.nodeValue.trim()) continue;

      const el = node.parentElement;
      if (!el || el.closest("script,style,title")) continue;
      if (!el.getClientRects().length) continue;

      const pt = sizePx(el) * 0.75; // 1 CSS px = 0.75 pt
      if (pt < min) {
        min = pt;
        at = node.nodeValue.trim().slice(0, 40);
      }
    }

    return { min, at };
  }

  // Bottoms must clear the footer by 4 mm; scrollHeight alone misses spill into main's padding.
  function footerClearance() {
    const limit = document.querySelector(".bar.foot").getBoundingClientRect().top - 4 * MM;

    let worst = 0;
    let worstAt = "";
    for (const el of document.querySelectorAll("main *")) {
      const rect = el.getBoundingClientRect();
      if (!rect.height) continue;

      if (rect.bottom - limit > worst) {
        worst = rect.bottom - limit;
        worstAt = (el.textContent || el.tagName).trim().slice(0, 30);
      }
    }

    const overflow = worst > 0.5 ? `by ${(worst / MM).toFixed(1)} mm at "${worstAt}"` : "";

    const bottoms = [...document.querySelectorAll("main > *")].map((el) => el.getBoundingClientRect().bottom);
    const slack = ((limit - Math.max(...bottoms)) / MM).toFixed(1);

    return { overflow, slack };
  }

  document.querySelectorAll("[data-qr]").forEach(fillQr);

  if (!/[?&]check\b/.test(location.search)) return;

  const { min, at } = smallestText();
  const { overflow, slack } = footerClearance();

  const root = document.documentElement;
  root.setAttribute("data-min-pt", min.toFixed(2));
  root.setAttribute("data-min-at", at.replace(/"/g, "'"));
  root.setAttribute("data-overflow", overflow);
  root.setAttribute("data-slack-mm", slack);
})();
