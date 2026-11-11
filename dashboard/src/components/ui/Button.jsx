// Adapted from Quickly frontend/src/components/ui/Button.jsx (MIT, see THIRD_PARTY_NOTICES.md):
// same variants and sizes, without class-variance-authority.
import { forwardRef } from 'react';
import { cn } from './cn';

const base =
  'inline-flex items-center justify-center gap-1.5 rounded-md text-sm font-medium transition-colors ' +
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary focus-visible:ring-offset-2 ' +
  'disabled:opacity-50 disabled:pointer-events-none no-underline hover:no-underline';

const variants = {
  default: 'bg-primary text-white hover:bg-primary/90',
  destructive: 'bg-red-500 text-white hover:bg-red-600',
  outline: 'border border-primary text-primary hover:bg-primary/10',
  secondary: 'bg-gray-100 text-gray-800 hover:bg-gray-200',
  ghost: 'bg-transparent hover:bg-primary/10 text-primary',
  link: 'underline-offset-4 hover:underline text-primary',
};

const sizes = { default: 'h-10 px-4', sm: 'h-8 px-3', lg: 'h-11 px-8' };

export const Button = forwardRef(function Button(
  { className, variant = 'default', size = 'default', as: Component = 'button', type, ...props },
  ref,
) {
  return (
    <Component
      ref={ref}
      type={Component === 'button' ? type || 'button' : type}
      className={cn(base, variants[variant], sizes[size], className)}
      {...props}
    />
  );
});
