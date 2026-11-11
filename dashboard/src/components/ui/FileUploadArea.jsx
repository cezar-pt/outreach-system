// Adapted from Quickly frontend/src/components/ui/FileUploadArea.jsx (MIT, see THIRD_PARTY_NOTICES.md):
// dashed drop area with a native file picker; reports the chosen file instead of re-dispatching events.
import { useState } from 'react';
import { cn } from './cn';

export function FileUploadArea({ accept, disabled, onFile, className, children }) {
  const [over, setOver] = useState(false);
  return (
    <label
      className={cn(
        'flex min-h-[3rem] w-full cursor-pointer items-center justify-center gap-2 rounded-md px-4 py-3 text-center',
        'border-2 border-dashed border-primary/55 text-sm font-medium text-primary transition-colors',
        'hover:bg-primary/10 hover:border-primary focus-within:ring-2 focus-within:ring-primary',
        over && 'bg-primary/15 border-primary',
        disabled && 'pointer-events-none cursor-not-allowed opacity-50',
        className,
      )}
      onDragOver={(e) => {
        e.preventDefault();
        if (!disabled) setOver(true);
      }}
      onDragLeave={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setOver(false);
      }}
      onDrop={(e) => {
        e.preventDefault();
        setOver(false);
        const file = e.dataTransfer.files?.[0];
        if (file && !disabled) onFile(file);
      }}
    >
      <input
        type="file"
        accept={accept}
        disabled={disabled}
        className="sr-only"
        onChange={(e) => {
          const file = e.target.files?.[0];
          if (file) onFile(file);
          e.target.value = '';
        }}
      />
      {children}
    </label>
  );
}
