// Runs in the page itself. Keeps the site's own answer to its search
// (/ro-RO/Trains/TrainsResult) exactly as the server sent it, so the
// relay hands back the same HTML a plain request used to get.
(function () {
  function hook() {
    var jq = window.jQuery;
    if (!jq) return false;
    jq(document).ajaxComplete(function (_e, xhr, settings) {
      if (settings && String(settings.url || '').indexOf('/Trains/TrainsResult') !== -1) {
        window.__intarzieriRaw = String(xhr.responseText || '');
        window.__intarzieriStatus = xhr.status;
      }
    });
    return true;
  }
  if (!hook()) document.addEventListener('DOMContentLoaded', hook, { once: true });
})();
