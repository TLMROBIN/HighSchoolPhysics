// Order browser owner updates by the session's server-issued timestamp.
window.hspCampusOwner = (() => {
  const key = "hsp-campus-active-owner";
  function read() {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    if (!raw.startsWith("{")) return {owner: raw, ts: -1};
    try {
      const marker = JSON.parse(raw);
      if (typeof marker.owner === "string" && marker.owner && Number.isSafeInteger(marker.ts)) return marker;
    } catch (_) {}
    return null;
  }
  function publish(owner, ts) {
    const stored = read();
    if (!stored || ts > stored.ts) {
      localStorage.setItem(key, JSON.stringify({owner, ts}));
      return true;
    }
    return stored.owner === owner;
  }
  return {key, read, publish};
})();
