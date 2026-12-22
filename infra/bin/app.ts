#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { PlatformChangesStack } from '../lib/stack';

const app = new cdk.App();

/** From cdk.context.json (git-ignored, see cdk.context.example.json) or `-c name=value`. */
function setting(name: string): string {
  const value = app.node.tryGetContext(name);
  if (!value) throw new Error(`Set "${name}": copy cdk.context.example.json to cdk.context.json and fill it in.`);
  return value;
}

new PlatformChangesStack(app, 'platform-changes-mcp', {
  // All Regional resources must live in one Region. The certificate is the exception: CloudFront needs it in us-east-1.
  env: { account: setting('account'), region: 'eu-north-1' },
  domain: setting('domain'),
  certificateArn: setting('certificateArn'),
  alertEmail: setting('alertEmail'), // required: a deploy without it would silently drop the alert subscription
});
