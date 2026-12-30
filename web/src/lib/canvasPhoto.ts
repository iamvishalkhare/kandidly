/**
 * Encode a canvas as a small photo. Safari can't write WebP and silently returns a
 * PNG instead (many times larger), so fall back to JPEG there.
 */
export function canvasToPhoto(canvas: HTMLCanvasElement, quality = 0.8): Promise<Blob | null> {
  const encode = (type: string) =>
    new Promise<Blob | null>(resolve => canvas.toBlob(resolve, type, quality));
  return encode('image/webp').then(blob =>
    blob && blob.type !== 'image/webp' ? encode('image/jpeg') : blob,
  );
}
