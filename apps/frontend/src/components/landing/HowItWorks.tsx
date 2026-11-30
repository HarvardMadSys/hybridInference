import { useT, type Translate } from '@/components/providers/useT';
import {
  LANDING_CARD,
  LANDING_CARD_BODY,
  LANDING_CARD_TITLE,
  LANDING_SECTION,
  LANDING_SECTION_BODY,
} from './landingStyles';
import { SectionHeading } from './SectionHeading';

interface Step {
  number: string;
  title: string;
  body: string;
}

const stepList = (t: Translate): Step[] => [
  {
    number: '1',
    title: t('landing.steps.signup_title', 'Sign up'),
    body: t(
      'landing.steps.signup_body',
      'Create a free account with your email — no credit card needed.',
    ),
  },
  {
    number: '2',
    title: t('landing.steps.key_title', 'Create an API key'),
    body: t('landing.steps.key_body', 'Generate a key from your dashboard in one click.'),
  },
  {
    number: '3',
    title: t('landing.steps.call_title', 'Call the API'),
    body: t(
      'landing.steps.call_body',
      'Use any OpenAI-compatible client. Just change the base URL.',
    ),
  },
];

export function HowItWorks(): JSX.Element {
  const t = useT();
  return (
    <section className={LANDING_SECTION} aria-labelledby="landing-steps">
      <SectionHeading
        id="landing-steps"
        eyebrow={t('landing.steps.eyebrow', 'Getting started')}
        title={t('landing.steps.title', 'Get started in three steps')}
      />

      <ol className={`${LANDING_SECTION_BODY} grid gap-4 md:grid-cols-3`}>
        {stepList(t).map((step) => (
          <li key={step.number} className={LANDING_CARD}>
            <span className="font-serif text-3xl leading-none text-crimson">
              {step.number.padStart(2, '0')}
            </span>
            <h3 className={`mt-4 ${LANDING_CARD_TITLE}`}>{step.title}</h3>
            <p className={`mt-1.5 ${LANDING_CARD_BODY}`}>{step.body}</p>
          </li>
        ))}
      </ol>
    </section>
  );
}
