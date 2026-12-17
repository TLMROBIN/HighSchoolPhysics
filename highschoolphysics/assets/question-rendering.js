(function () {
  "use strict";

  function renderQuestionMath(root) {
    if (!root) return;
    root.querySelectorAll(".question-content-image").forEach(image => {
      if (!image.closest(".student-workspace, .student-exam-workspace") || image.closest("a")) return;
      image.tabIndex = 0;
      image.setAttribute("role", "button");
      image.setAttribute("aria-label", "放大" + (image.alt || "题图"));
    });
    if (typeof window.renderMathInElement !== "function") return;
    window.renderMathInElement(root, {
      delimiters: [
        { left: "$$", right: "$$", display: true },
        { left: "\\[", right: "\\]", display: true },
        { left: "\\(", right: "\\)", display: false },
        { left: "$", right: "$", display: false }
      ],
      ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code", "option"],
      throwOnError: false,
      strict: "warn",
      trust: false,
      macros: {}
    });
  }

  window.HSPRenderQuestionMath = renderQuestionMath;
  document.addEventListener("keydown", event => {
    if ((event.key === "Enter" || event.key === " ") && event.target.matches('.question-content-image[role="button"]')) {
      event.preventDefault();
      event.target.click();
    }
  });
  // Delegation also covers paginated cards and feedback added after submission.
  document.addEventListener("click", function (event) {
    const image = event.target;
    if (!image.matches(".question-content-image") || !image.naturalWidth ||
        !image.closest(".student-workspace, .student-exam-workspace") || image.closest("a")) return;
    event.preventDefault(); // An image in an option label must not change the answer.
    const dialog = document.createElement("dialog");
    dialog.className = "question-zoom";
    dialog.setAttribute("aria-label", "放大题图");
    const close = document.createElement("button");
    close.textContent = "← 返回题目";
    const large = new Image();
    large.src = image.currentSrc || image.src;
    large.alt = image.alt;
    large.style.minWidth = Math.max(image.naturalWidth, image.clientWidth * 2) + "px";
    dialog.append(close, large);
    document.body.append(dialog);
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    dialog.showModal();
    history.pushState({questionZoom: true}, "", location.href);
    window.addEventListener("popstate", function dismiss(e) {
      e.stopImmediatePropagation();
      dialog.close();
      dialog.remove();
      document.body.style.overflow = overflow;
    }, {once: true, capture: true});
    dialog.onclick = () => history.back();
    dialog.oncancel = e => { e.preventDefault(); history.back(); };
  });
  document.addEventListener("DOMContentLoaded", function () {
    renderQuestionMath(document.querySelector("main") || document.body);
  });
})();
