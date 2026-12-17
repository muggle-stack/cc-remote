// A private HTTP device-center URL cannot be used to redeem a code. Prefer
// the Relay's configured public origin. Never interpolate unparsed URL text.
export function deviceInstallCommand(template: string, address: string, source: boolean): string {
  let url: URL;
  try {
    url = new URL(address);
  } catch {
    return "";
  }
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if ((url.protocol !== "https:" && !(loopback && url.protocol === "http:"))
      || url.username || url.password || url.search || url.hash || url.pathname !== "/"
      || !/^[a-zA-Z0-9.[\]:-]+$/.test(url.host)) return "";
  const relay = `'${url.origin}'`;
  return source ? `python -m cc_remote.device pair ${relay}`
    : template.replace("@ARGS@", `wrapper --relay ${relay}`);
}
