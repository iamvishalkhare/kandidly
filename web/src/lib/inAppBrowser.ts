/**
 * True inside the browser built into apps like LinkedIn, Instagram or Facebook.
 * Google refuses to sign people in there, and many block the microphone.
 */
export function isInAppBrowser(ua: string = navigator.userAgent): boolean {
  if (/FBAN|FBAV|Instagram|LinkedInApp|Twitter|Snapchat|MicroMessenger|Line\//i.test(ua)) return true;
  if (/Android/.test(ua)) return /; wv\)/.test(ua);
  // Every real iOS browser (Safari, Chrome, Firefox, Edge) says "Safari/"; web views don't.
  return /iPhone|iPad|iPod/.test(ua) && !/Safari\//.test(ua);
}
