import type { IncomingMessage, ServerResponse } from 'node:http';
import {
  dispositionName,
  openUpstream,
  ProxyError,
  resolveImportUrl,
} from '../server/linkProxy.js';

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
  let timedOut = false;
  const timeout = setTimeout(() => {
    timedOut = true;
    ctrl.abort();
  }, 30_000);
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
    await new Promise<void>((resolve) => {
      let seen = 0;
      let probe = Buffer.alloc(0);
      let pending: Buffer[] = [];
      let headersSent = false;
      let receivedAny = false;
      let finished = false;

      const finish = () => {
        if (finished) return;
        finished = true;
        clearTimeout(timeout);
        resolve();
      };

      const sendHeaders = () => {
        const documentType = type || 'application/octet-stream';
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
      };

      up.on('data', (chunk: Buffer) => {
        if (finished) return;
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        receivedAny = true;
        seen += buffer.length;
        if (seen > maxBytes) {
          up.destroy();
          if (!headersSent) sendError(res, new ProxyError(413, 'That file is larger than the configured download limit.'));
          else res.destroy();
          finish();
          return;
        }

        if (!headersSent) {
          pending.push(buffer);
          probe = Buffer.concat([probe, buffer]).subarray(0, 512);
          const expectedProbeLength = Number.isFinite(len) ? Math.min(len, 512) : 512;
          if (probe.length < expectedProbeLength) return;
          if (!validateDocumentProbe(type, probe) && !/html|xml/i.test(type)) {
            up.destroy();
            sendError(res, new ProxyError(415, 'The link did not return a PDF or EPUB file.'));
            finish();
            return;
          }
          sendHeaders();
          for (const part of pending) res.write(part);
          pending = [];
          return;
        }

        res.write(buffer);
      });

      up.on('end', () => {
        if (finished) return;
        if (!receivedAny) {
          if (!headersSent) sendError(res, new ProxyError(502, 'The link returned an empty file.'));
        } else if (!headersSent) {
          if (!validateDocumentProbe(type, probe) && !/html|xml/i.test(type)) {
            sendError(res, new ProxyError(415, 'The link did not return a PDF or EPUB file.'));
            finish();
            return;
          }
          sendHeaders();
          for (const part of pending) res.write(part);
        }
        res.end();
        finish();
      });

      up.on('error', () => {
        if (finished) return;
        if (!headersSent) {
          sendError(res, timedOut ? new ProxyError(504, 'The upstream download took too long.') : new ProxyError(502, 'The upstream download failed.'));
        }
        else res.destroy();
        finish();
      });
    });
  } catch (error) {
    clearTimeout(timeout);
    if (res.destroyed || !res.writable) return;
    sendError(res, timedOut ? new ProxyError(504, 'The upstream download took too long.') : error);
  }
}
