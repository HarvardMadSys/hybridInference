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
    signup: {
      kicker: 'Joining the study',
      title: 'Review the terms of {app_name}',
      intro: 'Please review the extra items for {app_name}.',
      confirmations: ['age', 'terms', 'study', 'publication'],
      submit: 'Continue',
    },
    sign_in: {
      kicker: 'Before you continue',
      title: 'Account terms',
      intro: 'Accept the terms to continue.',
      confirmations: ['terms', 'publication', 'study'],
      submit: 'Join the study',
      decline: 'Decline and sign out',
    },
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
