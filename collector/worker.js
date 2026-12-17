export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }
    const url = new URL(request.url);
    if (url.pathname !== "/ingest") {
      return new Response("Not Found", { status: 404 });
    }
    const len = Number(request.headers.get("content-length") || "0");
    if (len > 32768) {
      return new Response("Payload Too Large", { status: 413 });
    }

    let data;
    try {
      data = await request.json();
    } catch {
      return new Response("Bad JSON", { status: 400 });
    }
    if (!data || data.schema !== 1 || !data.install_id || !data.summary) {
      return new Response("Invalid schema", { status: 400 });
    }

    if (env.DB) {
      const specs = data.specs || {};
      await env.DB.prepare(
        "INSERT INTO daily_reports (received_at, install_id, app_version, gpu, gpu_vendor, backend, payload) VALUES (?, ?, ?, ?, ?, ?, ?)"
      )
        .bind(
          new Date().toISOString(),
          String(data.install_id).slice(0, 64),
          String(data.app_version || "").slice(0, 32),
          String(specs.gpu || "").slice(0, 128),
          String(specs.gpu_vendor || "").slice(0, 16),
          String(specs.backend || "").slice(0, 16),
          JSON.stringify(data)
        )
        .run();
    }

    return Response.json({ ok: true });
  },
};
