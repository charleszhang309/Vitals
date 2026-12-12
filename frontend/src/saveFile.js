import { useEffect, useRef, useState } from 'react';
import { request } from './api.js';

const octetStream = 'application/octet-stream';
// Web Share buffers the whole attachment. Above 100 MiB (or without a known
// size), let iOS handle the download without allocating a Blob in the page.
const shareLimit = 100 * 1024 * 1024;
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

function downloadMode(filename, type, size) {
  const { userAgent, platform, maxTouchPoints, standalone } = navigator;
  const ios = typeof standalone === 'boolean' || /iPhone|iPad|iPod/.test(userAgent)
    || (platform === 'MacIntel' && maxTouchPoints > 1);
  if (window.__TAURI__ || !ios) return 'anchor';
  // Probe before fetching so the separate-window fallback can use the original tap.
  if (Number.isSafeInteger(size) && size >= 0 && size <= shareLimit
    && typeof navigator.share === 'function' && typeof File === 'function'
    && navigator.canShare?.({ files: [new File([], filename, { type })] })) {
    return 'share';
  }
  return standalone || window.matchMedia('(display-mode: standalone)').matches ? 'window' : 'anchor';
}

export function useFileDownload(url, { filename, mime_type, image_type, size_bytes }) {
  const extension = /\.([^.]+)$/.exec(filename)?.[1].toLowerCase();
  const fallbackType = specificType(image_type) || types.get(extension) || specificType(mime_type) || octetStream;
  const mode = downloadMode(filename, fallbackType, size_bytes);
  const [preparing, setPreparing] = useState(false);
  const [retry, setRetry] = useState(null);
  const retryFile = useRef(null);
  const [fallback, setFallback] = useState(false);
  const [failed, setFailed] = useState(false);
  const transfer = useRef(null);
  useEffect(() => () => {
    transfer.current?.abort();
    retryFile.current = null;
  }, [url, filename]);

  function dismiss() {
    retryFile.current = null;
    setRetry(null);
  }

  useEffect(() => {
    if (retry !== 'share') return;
    const timer = setTimeout(dismiss, 60_000);
    return () => clearTimeout(timer);
  }, [retry]);

  function openFile() {
    // Even successful noopener navigations can return null. Keep a direct link either way.
    setFallback(true);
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
        retryFile.current = file;
        setRetry('share');
      } else {
        setFailed(true);
      }
    }
  }

  async function start() {
    if (transfer.current) return;
    setFailed(false);
    dismiss();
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
        setRetry('window');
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
    const file = retryFile.current;
    dismiss();
    if (file) shareFile(file);
    else if (retry === 'window') openFile();
  }

  return { mode, preparing, failed, start, save: retry ? save : null, dismiss, fallback: fallback ? url : null };
}
