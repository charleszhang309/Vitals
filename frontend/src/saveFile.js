import { useEffect, useRef, useState } from 'react';
import { request } from './api.js';

const octetStream = 'application/octet-stream';
const types = new Map(Object.entries({
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', gif: 'image/gif',
  webp: 'image/webp', avif: 'image/avif', bmp: 'image/bmp', ico: 'image/x-icon',
  heic: 'image/heic', heif: 'image/heif', tif: 'image/tiff', tiff: 'image/tiff',
  pdf: 'application/pdf', txt: 'text/plain', csv: 'text/csv', zip: 'application/zip',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  mp3: 'audio/mpeg', m4a: 'audio/mp4', mp4: 'video/mp4', mov: 'video/quicktime',
}));

function specificType(value) {
  const type = value?.split(';', 1)[0].trim().toLowerCase();
  return type === octetStream || type === 'binary/octet-stream' ? '' : type;
}

function downloadMode(filename, type) {
  const { userAgent, platform, maxTouchPoints, standalone } = navigator;
  const ios = typeof standalone === 'boolean' || /iPhone|iPad|iPod/.test(userAgent)
    || (platform === 'MacIntel' && maxTouchPoints > 1);
  if (window.__TAURI__ || !ios) return 'anchor';
  // Probe before fetching so the separate-window fallback can use the original tap.
  if (typeof navigator.share === 'function' && typeof File === 'function'
    && navigator.canShare?.({ files: [new File([], filename, { type })] })) {
    return 'share';
  }
  return standalone || window.matchMedia('(display-mode: standalone)').matches ? 'window' : 'anchor';
}

export function useFileDownload(url, { filename, mime_type, image_type, size_bytes }) {
  const extension = /\.([^.]+)$/.exec(filename)?.[1].toLowerCase();
  const fallbackType = types.get(extension) || specificType(image_type) || specificType(mime_type) || octetStream;
  const mode = downloadMode(filename, fallbackType);
  const [preparing, setPreparing] = useState(false);
  const [retry, setRetry] = useState(null);
  const [failed, setFailed] = useState(false);
  const transfer = useRef(null);
  useEffect(() => () => transfer.current?.abort(), [url, filename]);

  function openFile() {
    try {
      window.open(url, '_blank', 'noopener');
    } catch {
      setFailed(true);
    }
  }

  async function shareFile(file, signal) {
    try {
      await navigator.share({ files: [file] });
    } catch (error) {
      if (signal?.aborted || error.name === 'AbortError') return;
      if (signal && error.name === 'NotAllowedError') {
        // A second tap restores the activation that may expire during the fetch.
        setRetry(() => () => shareFile(file));
      } else {
        setFailed(true);
      }
    }
  }

  async function start() {
    if (transfer.current) return;
    setFailed(false);
    setRetry(null);
    if (mode === 'window') {
      openFile();
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    transfer.current = controller;
    setPreparing(true);
    try {
      // Match the upload allowance for a large transfer over a slow connection.
      const timeoutMs = Math.min(2 ** 31 - 1, 180_000 + Math.ceil((size_bytes ?? 0) / 125));
      const file = await request(url, { credentials: 'same-origin', signal, timeoutMs }, async (response) => {
        const type = specificType(response.headers.get('Content-Type')) || fallbackType;
        return new File([await response.blob()], filename, { type });
      });
      if (signal.aborted) return;
      setPreparing(false);
      if (navigator.canShare?.({ files: [file] })) {
        await shareFile(file, signal);
      } else {
        // A separate window also needs a fresh tap if the prepared file is unsupported.
        setRetry(() => openFile);
      }
    } catch (error) {
      if (!signal.aborted && error.name !== 'AbortError') setFailed(true);
    } finally {
      if (transfer.current === controller) {
        transfer.current = null;
        setPreparing(false);
      }
    }
  }

  function save() {
    setRetry(null);
    retry?.();
  }

  return { mode, preparing, failed, start, save: retry ? save : null };
}
