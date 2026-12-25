// Watches the bridge beacon on behalf of module.js, and keeps time for it.
//
// Why a worker: a browser slows the timers of a page it does not show (hidden tab, covered window)
// down to a single wake-up per minute, but timers in a worker keep running. So the worker keeps
// looking for a beacon, and the page asks it for a wake-up whenever it has to wait for something.

let timer = null;

async function check() {
  try {
    // relative to this file: <module folder>/bridge/beacon.json
    const res = await fetch(`bridge/beacon.json?t=${Date.now()}`, {cache: "no-store"});
    if ( res.ok ) postMessage({beacon: await res.json()});
  }
  catch ( err ) {
    postMessage({unreachable: true});       // file missing or not served: nothing to report
  }
}

async function loop(interval) {
  await check();
  timer = setTimeout(loop, interval, interval);   // one request at a time
}

onmessage = event => {
  const data = event.data;
  if ( data && typeof data === "object" && "wake" in data ) {            // a timer for the page
    setTimeout(() => postMessage({wake: data.wake}), Math.max(0, Number(data.ms) || 0));
    return;
  }
  clearTimeout(timer);
  loop(Math.max(100, Number(data) || 250));
};
