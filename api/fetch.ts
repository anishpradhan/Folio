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

function allowedContentType(value: string): boolean {
  const type = value.split(';')[0].trim().toLowerCase();
  return (
    type === '' ||
    type === 'application/octet-stream' ||
    type === 'application/pdf' ||
    type === 'application/x-pdf' ||
    type === 'application/epub+zip' ||
    type === 'text/html' ||
    type === 'application/xhtml+xml' ||
    type === 'text/xml' ||
    type === 'application/xml'
  );
}

function validateDocumentProbe(type: string, probe: Buffer): boolean {
  const prefix = probe.subarray(0, 512);
  const text = prefix.toString('utf8');
  if (/html|xml/i.test(type) || /^\s*(?:<!doctype\s+html|<html|<\?xml|<body)/i.test(text)) return true;
  if (prefix.subarray(0, 5).toString('ascii') === '%PDF-') return true;
  if (prefix.length >= 4 && prefix[0] === 0x50 && prefix[1] === 0x4b && prefix[2] === 0x03 && prefix[3] === 0x04) return true;
  return false;
}

export default async function handler(
  req: IncomingMessage & { method?: string; url?: string },
  res: ServerResponse,
) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type');
  if (req.method === 'OPTIONS') {
    res.statusCode = 204;
    res.end();
    return;
  }
  if (req.method !== 'GET') {
    res.setHeader('Allow', 'GET');
    return sendError(res, new ProxyError(405, 'Method not allowed.'));
  }

  let target: string | null;
  try {
    target = new URL(req.url ?? '/', 'http://localhost').searchParams.get('url');
  } catch {
    return sendError(res, new ProxyError(400, 'That doesn’t look like a web link.'));
  }
  if (!target) return sendError(res, new ProxyError(400, 'No link was given.'));

  const ctrl = new AbortController();
  const timeout = setTimeout(() => ctrl.abort(), 30_000);
  res.on('close', () => {
    clearTimeout(timeout);
    if (!res.writableFinished) ctrl.abort();
  });

  try {
    const resolved = resolveImportUrl(target);
    const { res: up, url } = await openUpstream(resolved.href, false, ctrl.signal);
    ctrl.signal.addEventListener('abort', () => up.destroy(), { once: true });
    const maxBytes = readLimit();
    const len = Number(up.headers['content-length']);
    if (Number.isFinite(len) && len > maxBytes) {
      up.destroy();
      throw new ProxyError(413, 'That file is larger than the configured download limit.');
    }

    const type = String(up.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
    if (!allowedContentType(type)) {
      up.destroy();
      throw new ProxyError(415, 'The link did not return a PDF, EPUB, or supported document page.');
    }

    const name = dispositionName(up.headers['content-disposition']);
    let seen = 0;
    let probe = Buffer.alloc(0);
    let headersSent = false;
    let receivedAny = false;

    up.on('data', (chunk: Buffer) => {
      const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      receivedAny = true;
      seen += buffer.length;
      if (seen > maxBytes) {
        up.destroy();
        if (!headersSent) sendError(res, new ProxyError(413, 'That file is larger than the configured download limit.'));
        else res.destroy();
        return;
      }

      if (!headersSent) {
        probe = Buffer.concat([probe, buffer], probe.length + buffer.length).subarray(0, 512);
        if (probe.length < 512 && seen < len) return;
        if (!validateDocumentProbe(type, probe) && !/html|xml/i.test(type)) {
          up.destroy();
          sendError(res, new ProxyError(415, 'The link did not return a PDF or EPUB file.'));
          return;
        }

        const documentType = validateDocumentProbe(type, probe) ? type || 'application/octet-stream' : type;
        res.writeHead(200, {
          'Content-Type': documentType,
          ...(len ? { 'Content-Length': String(len) } : {}),
          'X-Folio-Proxy': '1',
          'X-Final-Url': encodeURI(url.href),
          ...(name ? { 'X-Filename': encodeURIComponent(name) } : {}),
          'Cache-Control': documentType.includes('pdf') || documentType.includes('epub') ? 'public, s-maxage=3600, stale-while-revalidate=86400' : 'no-store',
          'X-Content-Type-Options': 'nosniff',
        });
        headersSent = true;
      }

      if (headersSent) res.write(buffer);
    });

    up.on('end', () => {
      clearTimeout(timeout);
      if (!receivedAny) {
        if (!headersSent) sendError(res, new ProxyError(502, 'The link returned an empty file.'));
        else res.destroy();
      } else if (!headersSent) {
        if (!validateDocumentProbe(type, probe) && !/html|xml/i.test(type)) {
          sendError(res, new ProxyError(415, 'The link did not return a PDF or EPUB file.'));
        } else {
          res.writeHead(200, {
            'Content-Type': type || 'application/octet-stream',
            'Content-Length': String(seen),
            'X-Folio-Proxy': '1',
            'X-Final-Url': encodeURI(url.href),
            ...(name ? { 'X-Filename': encodeURIComponent(name) } : {}),
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
          });
          res.end(probe);
        }
      } else {
        res.end();
      }
    });

    up.on('error', () => {
      clearTimeout(timeout);
      if (!headersSent) sendError(res, new ProxyError(502, 'The upstream download failed.'));
      else res.destroy();
    });
  } catch (error) {
    clearTimeout(timeout);
    if (ctrl.signal.aborted) return;
    sendError(res, error);
  }
}
