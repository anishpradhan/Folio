import type { IncomingMessage, ServerResponse } from 'node:http';
import {
  dispositionName,
  openUpstream,
  ProxyError,
  resolveImportUrl,
} from '../server/linkProxy';

const DEFAULT_MAX_BYTES = 50 * 1024 * 1024;
const MAX_ALLOWED_BYTES = 600 * 1024 * 1024;

function readLimit(): number {
  const configured = Number(process.env.FOLIO_LINK_MAX_BYTES);
  if (Number.isFinite(configured) && configured > 0) {
    return Math.min(Math.floor(configured), MAX_ALLOWED_BYTES);
  }
  return DEFAULT_MAX_BYTES;
}

function sendError(res: ServerResponse, error: unknown) {
  const err = error instanceof ProxyError ? error : new ProxyError(500, 'The download failed.');
  if (!(error instanceof ProxyError)) console.error('[folio link import]', error);
  if (res.headersSent) return res.destroy();
  res.writeHead(err.status, {
    'Content-Type': 'application/json',
    'X-Folio-Proxy': '1',
    'Cache-Control': 'no-store',
  });
  res.end(JSON.stringify({ error: err.message }));
}

function isAllowedDocumentStream(up: IncomingMessage): boolean {
  const type = String(up.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
  return (
    type === '' ||
    type === 'application/octet-stream' ||
    type === 'application/pdf' ||
    type === 'application/epub+zip' ||
    type === 'text/html' ||
    type === 'application/xhtml+xml' ||
    type === 'text/xml' ||
    type === 'application/xml'
  );
}

export default async function handler(req: IncomingMessage & { method?: string; url?: string }, res: ServerResponse) {
  if (req.method !== 'GET') {
    res.setHeader('Allow', 'GET');
    return sendError(res, new ProxyError(405, 'Method not allowed.'));
  }

  const target = new URL(req.url ?? '/', 'http://localhost').searchParams.get('url');
  if (!target) return sendError(res, new ProxyError(400, 'No link was given.'));

  const ctrl = new AbortController();
  const timeout = setTimeout(() => ctrl.abort(), 30_000);
  res.on('close', () => {
    clearTimeout(timeout);
    if (!res.writableFinished) ctrl.abort();
  });

  try {
    const startedAt = Date.now();
    const resolved = resolveImportUrl(target);
    const { res: up, url } = await openUpstream(resolved.href, false, ctrl.signal);
    const upstreamMs = Date.now() - startedAt;
    const maxBytes = readLimit();
    const len = Number(up.headers['content-length']);
    if (Number.isFinite(len) && len > maxBytes) {
      up.destroy();
      throw new ProxyError(413, 'That file is larger than the configured download limit.');
    }
    if (!isAllowedDocumentStream(up)) {
      up.destroy();
      throw new ProxyError(415, 'The link did not return a PDF, EPUB, or supported document page.');
    }

    const type = String(up.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
    const name = dispositionName(up.headers['content-disposition']);
    res.writeHead(200, {
      'Content-Type': type || 'application/octet-stream',
      ...(len ? { 'Content-Length': String(len) } : {}),
      'X-Folio-Proxy': '1',
      'X-Final-Url': encodeURI(url.href),
      'X-Folio-Upstream-Ms': String(upstreamMs),
      ...(name ? { 'X-Filename': encodeURIComponent(name) } : {}),
      'Cache-Control': 'public, s-maxage=3600, stale-while-revalidate=86400',
      'X-Content-Type-Options': 'nosniff',
    });

    let seen = 0;
    let sentAny = false;
    up.on('data', (chunk: Buffer) => {
      sentAny = true;
      seen += chunk.length;
      if (seen > maxBytes) {
        up.destroy();
        res.destroy();
      }
    });
    up.on('end', () => {
      if (!sentAny) {
        res.destroy();
      }
    });
    up.on('error', () => res.destroy());
    up.pipe(res);
  } catch (error) {
    if (ctrl.signal.aborted) return;
    sendError(res, error);
  } finally {
    clearTimeout(timeout);
  }
}
