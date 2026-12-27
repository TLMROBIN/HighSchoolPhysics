// Order browser owner updates by the session's server-issued timestamp.
window.hspCampusOwner = (() => {
  const key = "hsp-campus-active-owner";
  const logoutKey = "hsp-logout";
  const validTs = value => Number.isSafeInteger(value) && value >= 0;
  function parse(raw) {
    if (raw === null) return null;
    if (!raw.startsWith("{")) return {owner: raw};
    try {
      const marker = JSON.parse(raw);
      if (typeof marker.owner === "string" && marker.owner) return marker;
    } catch (_) {}
    return {};
  }
  function track(owner, ts, freeze) {
    if (!owner) return {start: () => true, check: () => true, onStorage: () => {}, stop: () => {}};
    let stopped = false;
    let heals = 0;
    let logoutSignal;
    try { logoutSignal = localStorage.getItem(logoutKey); } catch (_) {}

    function stop() { stopped = true; }
    function reject() {
      if (!stopped) {
        stop();
        freeze();
      }
      return false;
    }
    function active() {
      return !stopped && (localStorage.getItem(logoutKey) === logoutSignal || reject());
    }
    function reconcile(incoming, initializing = false) {
      for (let writes = 0; active(); writes += 1) {
        const stored = parse(localStorage.getItem(key));
        if (!stored && !initializing) return reject();
        const observed = [stored, incoming].filter(Boolean);
        for (const other of observed) {
          if (other.owner === owner && validTs(other.ts) && (!validTs(ts) || other.ts > ts)) ts = other.ts;
        }
        if (observed.some(other => other.owner !== owner &&
            (!validTs(other.ts) || !validTs(ts) || other.ts >= ts))) return reject();
        if (!validTs(ts) || (stored && stored.owner === owner && stored.ts === ts) || writes === 3) return true;
        const healing = Boolean(stored && stored.owner !== owner);
        if (healing && heals >= 3) return true;
        // Check the logout signal again before writing, then verify the write by reading back.
        if (!active()) return false;
        if (healing) heals += 1;
        localStorage.setItem(key, JSON.stringify({owner, ts}));
        initializing = false;
      }
      return false;
    }
    function onStorage(event) {
      if (event.storageArea && event.storageArea !== localStorage) return;
      if (event.key === null || (event.key === key && event.newValue === null) ||
          (event.key === logoutKey && event.newValue !== null)) reject();
      else if (event.key === key) reconcile(parse(event.newValue));
      else if (event.key === logoutKey) active();
    }
    return {start: () => reconcile(null, true), check: () => reconcile(null), onStorage, stop};
  }
  return {track};
})();
