/**
 * Type definitions for veto intercept proxy.
 *
 * @module proxy/types
 */

export interface ProxyConfig {
  /** Port for the local proxy to listen on. Default: 8080 */
  port: number;
  /** Upstream target URL. Default: https://api.openai.com */
  target: string;
  /** Largest answer with a tool call to check, in bytes. Strict mode blocks larger ones. Default: 1MB */
  maxBufferBytes: number;
  /** Path to veto config directory. Default: ./veto */
  configDir: string;
  /** SSE format to intercept. 'auto' detects from target URL. Default: 'auto' */
  format?: 'openai' | 'anthropic' | 'auto';
}
