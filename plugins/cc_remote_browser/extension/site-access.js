const ALL_SITE_PATTERNS = ['https://*/*', 'http://*/*'];

function sitePattern(url) {
  return url.protocol + '//' + url.hostname + '/*';
}

function allSitesGranted() {
  return chrome.permissions.contains({ origins: ALL_SITE_PATTERNS });
}
