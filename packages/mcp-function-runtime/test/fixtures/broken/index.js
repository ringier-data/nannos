// Fixture: a schema entry without its function.
export const schema = {
  present: { description: 'Has a function.' },
  missing: { description: 'Has no function.' },
};

export async function present() {
  return 'ok';
}
