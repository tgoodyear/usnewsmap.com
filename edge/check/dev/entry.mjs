// The local Worker's entry (dev/local.sh). worker.mjs also exports constants and helpers for its tests, and the local
// runtime refuses a module whose named exports aren't handlers, so this passes on the default export alone.
export { default } from "../worker.mjs";
