// Labeled controls. The input style follows Quickly frontend/src/components/ui/Input.jsx
// (MIT, see THIRD_PARTY_NOTICES.md).
import { cn } from './cn';

const control =
  'block w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm placeholder:text-gray-400 ' +
  'focus:outline-none focus:ring-2 focus:ring-primary focus:border-primary disabled:cursor-not-allowed disabled:opacity-50';

export function Field({ label, help, error, children, className }) {
  return (
    <label className={cn('flex flex-col gap-1', className)}>
      {label && <span className="text-sm font-medium text-gray-700">{label}</span>}
      {children}
      {help && !error && <span className="text-xs text-gray-500">{help}</span>}
      {error && <span className="text-sm text-red-600">{error}</span>}
    </label>
  );
}

export function Input({ className, ...props }) {
  return <input className={cn(control, 'h-10', className)} {...props} />;
}

export function TextArea({ className, ...props }) {
  return <textarea className={cn(control, 'min-h-[5rem]', className)} {...props} />;
}

export function Select({ className, children, ...props }) {
  return (
    <select className={cn(control, 'h-10', className)} {...props}>
      {children}
    </select>
  );
}
