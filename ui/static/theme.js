// Applies the saved theme before first paint (dark by default). Kept separate: the CSP forbids inline scripts.
(function () {
  var t = "dark";
  try { t = localStorage.getItem("fx-theme") || "dark"; } catch (e) { /* storage unavailable */ }
  try {
    var q = new URLSearchParams(location.search).get("theme");
    if (q === "dark" || q === "light") t = q;
  } catch (e) { /* ignore */ }
  document.documentElement.setAttribute("data-theme", t === "light" ? "light" : "dark");
})();
