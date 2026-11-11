// Join truthy class names (Quickly uses classnames + tailwind-merge; plain joining is enough here).
export function cn(...values) {
  return values.flat().filter(Boolean).join(' ');
}
