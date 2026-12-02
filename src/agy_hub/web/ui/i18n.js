/**
 * Pure UI bilingual i18n core (default EN, toggleable ZH).
 * Zero network calls, zero browser storage access, zero biz imports.
 */

import { EN_MESSAGES } from './i18n_en.js';
import { ZH_MESSAGES } from './i18n_zh.js';

export const DEFAULT_LOCALE = 'en';

export const SUPPORTED_LOCALES = Object.freeze(['en', 'zh']);

export const I18N_DICTIONARIES = Object.freeze({
  en: EN_MESSAGES,
  zh: ZH_MESSAGES,
});

export function normalizeLocale(raw) {
  const cleaned = String(raw ?? '').trim().toLowerCase();
  if (cleaned === 'zh' || cleaned === 'zh-cn' || cleaned === 'zh-hans') {
    return 'zh';
  }
  return DEFAULT_LOCALE;
}

export function t(key, vars = {}, locale = DEFAULT_LOCALE) {
  const resolved = normalizeLocale(locale);
  const dict = I18N_DICTIONARIES[resolved] || I18N_DICTIONARIES[DEFAULT_LOCALE];
  if (!Object.prototype.hasOwnProperty.call(dict, key)) {
    return String(key);
  }
  const template = dict[key];
  return template.replace(/\{(\w+)\}/g, (_m, k) =>
    Object.prototype.hasOwnProperty.call(vars || {}, k) ? String(vars[k] ?? '') : `{${k}}`,
  );
}
