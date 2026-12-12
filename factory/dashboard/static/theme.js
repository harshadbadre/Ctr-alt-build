// Applies the saved theme before first paint (dark by default). Kept separate: the CSP forbids inline scripts.
(function () {
  var t = "dark";
  try { t = localStorage.getItem("fx-theme") || "dark"; } catch (e) { /* storage unavailable */ }
  document.documentElement.setAttribute("data-theme", t);
})();
