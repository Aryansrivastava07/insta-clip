async ([name, variables]) => {
  // Use the query document and feature flags shipped with this inbox session.
  const document = require(name + ".graphql");
  const environment = require("PolarisRelayEnvironment");
  for (const [key, provider] of Object.entries(document.params.providedVariables || {})) {
    variables[key] = provider.get();
  }
  let timer;
  try {
    const response = await Promise.race([
      environment.getNetwork().execute(document.params, variables, { force: true }).toPromise(),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("Inbox query timed out")), 45000);
      }),
    ]);
    if (!response.data || response.errors?.length) throw new Error("Inbox query failed");
    return response.data;
  } finally {
    clearTimeout(timer);
  }
}
