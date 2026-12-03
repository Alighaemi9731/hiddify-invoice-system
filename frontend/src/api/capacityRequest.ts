export async function capacityRequest<T>(scope: string, resellerId: number, amount: number,
  submit: (key: string) => Promise<T>): Promise<T> {
  const operation = "capacity:" + JSON.stringify([scope, resellerId, amount]);
  const key = sessionStorage.getItem(operation) || crypto.randomUUID();
  sessionStorage.setItem(operation, key);
  const result = await submit(key);
  sessionStorage.removeItem(operation);
  return result;
}
