export function shouldUseNamedPipeFallback(
  method: string,
  pathname: string,
  _timedOut: boolean,
  body?: string,
): boolean {
  const normalizedMethod = method.toUpperCase();
  const safeRead = normalizedMethod === "GET" || normalizedMethod === "HEAD" || normalizedMethod === "OPTIONS"
    || (normalizedMethod === "POST" && pathname === "/subtitle-imports/preview");
  // A TypeError may also mean "committed, reply lost".
  const cleanup = normalizedMethod === "POST" && pathname === "/diagnostics/cache-cleanup";
  if (safeRead || cleanup || (normalizedMethod === "POST" && pathname === "/jobs/preflight")) {
    return true;
  }
  if (
    normalizedMethod !== "POST" ||
    !["/jobs", "/subtitle-jobs", "/accounts"].includes(pathname) ||
    !body
  ) {
    return false;
  }
  try {
    const payload = JSON.parse(body) as { client_request_id?: unknown };
    return (
      typeof payload.client_request_id === "string" &&
      payload.client_request_id.trim().length > 0
    );
  } catch {
    return false;
  }
}
