/** What to tell someone whose apiKey turned out to have no value. */
export const EMPTY_API_KEY_PROBLEM = 'apiKey was passed, but it\'s empty. Check the variable it comes from, '
  + 'or leave apiKey out if you don\'t use Veto Cloud.';

/** True when an apiKey was passed without a value, such as an environment variable that isn't set. */
export function isEmptyApiKey(options: { apiKey?: string }): boolean {
  return Object.prototype.hasOwnProperty.call(options, 'apiKey') && !options.apiKey?.trim();
}
