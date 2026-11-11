import forms from '@tailwindcss/forms';

// Layout and component classes follow the Quickly dashboard (MIT, see THIRD_PARTY_NOTICES.md).
// The primary color is a CSS variable set at runtime from the configured brand accent, so the
// built bundle carries no business identity.
export default {
  content: ['./index.html', './src/**/*.{js,jsx}'],
  theme: {
    extend: {
      colors: {
        primary: 'rgb(var(--primary) / <alpha-value>)',
      },
    },
  },
  plugins: [forms],
};
