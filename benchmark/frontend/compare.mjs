import { readReport, summary } from './common/report.mjs';

const dirs = process.argv.slice(2);
if (dirs.length !== 2) throw new Error('Usage: node compare.mjs BASE_DIR CANDIDATE_DIR');
const [base, candidate] = await Promise.all(dirs.map(readReport));
process.stdout.write(summary(base, candidate));
