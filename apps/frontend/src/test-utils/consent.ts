import type { ConsentCopy } from '@/config/site-config-document.server';

// Synthetic policy. Each distribution tests the actual text it publishes.
export const consentTerms: { en: ConsentCopy } = {
  en: {
    header: 'Updated today for {app_name}.',
    overview: '{app_name} is an example service.',
    data_use: [
      '{app_name} data use. Questions go to {contact_email}.',
      'Example publication policy.',
    ],
    signup_intro: 'Please review the extra items for {app_name}.',
    gate_title: 'Account terms',
    gate_intro: 'Accept the terms to continue.',
    notice: 'Example data notice.',
    items: [
      {
        id: 'study',
        title: 'Study',
        body: [
          'Example scope:',
          ['First item', 'Second item'],
          { contact: 'Contact {contact_email}.', fallback: 'Contact the operator.' },
        ],
        label: 'I agree to join the study.',
      },
      {
        id: 'publication',
        title: 'Publication',
        body: ['Example limits.'],
        label: 'I agree to publication.',
      },
    ],
  },
};
