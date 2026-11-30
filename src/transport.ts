export function shouldUseNamedPipeFallback(
  method: string,
  pathname: string,
  timedOut: boolean,
  body?: string,
): boolean {
  const normalizedMethod = method.toUpperCase();
  const safeRead = normalizedMethod === "GET" || normalizedMethod === "HEAD" || normalizedMethod === "OPTIONS"
    || (normalizedMethod === "POST" && pathname === "/subtitle-imports/preview");
  const retryableMutation = pathname === "/diagnostics/cache-cleanup";
  if (!timedOut || safeRead || retryableMutation) {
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
