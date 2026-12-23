/*
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/* Shared relative-path validation and same-origin fetch guard for OASE HTML viewers. */

function isSafeRelativePath(p) {
  if (typeof p !== 'string' || !p || p !== p.trim()) return false;
  /* Reject C0/C1 controls, backslashes, query/fragment delimiters, and ':'/'|' (schemes & Windows drives). */
  var forbidden = /[\x00-\x1f\x7f-\x9f\\:?#|]/;
  if (forbidden.test(p) || p.charAt(0) === '/' || /%(?:2e|2f)/i.test(p)) return false;
  var decoded;
  try {
    decoded = decodeURIComponent(p);
  } catch (e) {
    return false;
  }
  if (decoded !== decoded.trim() || decoded.indexOf('%') !== -1 || forbidden.test(decoded)) {
    return false;
  }
  var parts = p.split('/');
  var parentCount = 0;
  var sawSegment = false;
  for (var i = 0; i < parts.length; i++) {
    var seg = parts[i];
    if (seg === '') return false;
    if (seg === '..') {
      if (sawSegment || parentCount >= 2) return false;
      parentCount++;
    } else if (seg === '.') {
      if (sawSegment) return false;
    } else {
      sawSegment = true;
    }
  }
  if (!sawSegment) return false;
  try {
    var resolved = new URL(p, window.location.href);
    if (resolved.protocol !== window.location.protocol) return false;
    if (resolved.hostname !== window.location.hostname) return false;
    if (window.location.protocol === 'file:') {
      var baseDir = window.location.pathname.replace(/\/[^/]*$/, '');
      var baseSegs = baseDir.split('/');
      /* Keep Windows drive segment ('/D:/') locked as root on file:///D:/... URLs. */
      var rootDepth = baseSegs.length > 1 && /^[A-Za-z][:|]$/.test(baseSegs[1]) ? 2 : 1;
      var minDepth = Math.max(rootDepth, baseSegs.length - parentCount);
      var allowedPrefix = baseSegs.slice(0, minDepth).join('/') + '/';
      if (resolved.pathname.indexOf(allowedPrefix) !== 0) return false;
    } else if (
      window.location.origin &&
      window.location.origin !== 'null' &&
      resolved.origin !== window.location.origin
    ) {
      return false;
    }
  } catch (e) {
    return false;
  }
  return true;
}

function fetchSafe(p) {
  if (!isSafeRelativePath(p)) {
    return Promise.reject(
      new Error('Invalid file path. Only relative same-origin paths are allowed.')
    );
  }
  var hasOrigin = Boolean(window.location.origin && window.location.origin !== 'null');
  var opts = { redirect: 'error' };
  if (hasOrigin) {
    opts.mode = 'same-origin';
  }
  return fetch(p, opts).then(function(r) {
    if (r.redirected) {
      throw new Error('Blocked redirected response');
    }
    if (r.url) {
      var finalUrl;
      try {
        finalUrl = new URL(r.url, window.location.href);
      } catch (e) {
        throw new Error('Blocked response with invalid URL');
      }
      if (hasOrigin) {
        if (finalUrl.origin !== window.location.origin) {
          throw new Error('Blocked cross-origin response');
        }
      } else if (
        finalUrl.protocol !== window.location.protocol ||
        finalUrl.hostname !== window.location.hostname
      ) {
        throw new Error('Blocked cross-origin response');
      }
    }
    return r;
  });
}
