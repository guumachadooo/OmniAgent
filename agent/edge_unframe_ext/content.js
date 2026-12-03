(function () {
  "use strict";
  try {
    const root = document.documentElement;
    if (root) {
      root.setAttribute("data-cavern-unframe-ext", "1.0.0");
    }
  } catch (_err) {
    // ignore
  }
})();
