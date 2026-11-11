// Adapted from Quickly frontend/src/components/ui/Card.jsx (MIT, see THIRD_PARTY_NOTICES.md).
import { cn } from './cn';

export function Card({ className, children, ...props }) {
  return (
    <div className={cn('bg-white rounded-lg shadow p-4', className)} {...props}>
      {children}
    </div>
  );
}

export function CardTitle({ children, className, aside }) {
  return (
    <div className={cn('mb-3 flex items-center justify-between gap-3', className)}>
      <h2 className="text-lg font-semibold">{children}</h2>
      {aside}
    </div>
  );
}
