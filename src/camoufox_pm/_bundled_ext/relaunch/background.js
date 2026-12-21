// Camoufox Relaunch
//
// Closes this profile's browser and opens it again, without going back to the
// manager's window. The manager does the work: a relaunch goes through the
// ordinary launch path, which already draws the next sticky proxy port and
// resolves the machine from the profile's fingerprint_mode, so the new session
// is genuinely new rather than a cosmetic restart. If the profile is set to
// wipe its data on close, the close does that too.
//
// The request is deliberately fire-and-forget. This button lives inside the
// browser the manager is about to kill, so the connection dies mid-flight and
// there is no response to wait for: the manager accepts the request, answers
// 202 and finishes the job in a task of its own.
//
// config.json is written by the launcher on every launch:
//   { profile_id, manager_url }

let busy = false;
let config = null;

function managerUrl(path) {
  const base = (config && config.manager_url) || 'http://127.0.0.1:8000';
  return `${base.replace(/\/+$/, '')}${path}`;
}

async function relaunch() {
  if (busy) return;
  if (!config || !config.profile_id) {
    console.error('camoufox-pm relaunch: no profile_id in config.json');
    return;
  }
  busy = true;
  browser.browserAction.setTitle({ title: 'Relaunching...' });
  browser.browserAction.setBadgeText({ text: '...' });
  try {
    browser.browserAction.setBadgeBackgroundColor({ color: '#4c8dff' });
  } catch (_) {}

  try {
    await fetch(managerUrl(`/api/v1/profiles/${config.profile_id}/relaunch`), {
      method: 'POST',
    });
    // Nothing is read from the response and nothing is reset afterwards: by
    // now this browser is being torn down. A reply that does arrive means the
    // manager refused before closing anything, which it reports in its log.
  } catch (e) {
    // A network error is the expected case, not a failure: the browser went
    // away while the request was open. Anything real is in data/manager.log.
    console.warn('camoufox-pm relaunch: connection ended', e);
  }
}

browser.browserAction.onClicked.addListener(relaunch);

async function start() {
  try {
    const resp = await fetch(browser.runtime.getURL('config.json'));
    config = await resp.json();
  } catch (e) {
    console.warn('camoufox-pm relaunch: no config.json', e);
    config = {};
  }
  browser.browserAction.setTitle({ title: 'Relaunch this profile' });
}

start();
