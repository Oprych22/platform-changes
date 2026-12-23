import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subs from 'aws-cdk-lib/aws-sns-subscriptions';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as s3deploy from 'aws-cdk-lib/aws-s3-deployment';
import * as acm from 'aws-cdk-lib/aws-certificatemanager';
import * as iam from 'aws-cdk-lib/aws-iam';

// The certificate lives in us-east-1 (CloudFront requirement) and was requested with the CLI, because it must wait
// for a DNS record added by hand in Cloudflare. It is referenced here by ARN and is not managed by this stack.
export interface PlatformChangesProps extends cdk.StackProps {
  readonly domain: string;
  readonly certificateArn: string;
  readonly alertEmail: string;
}

/**
 * Platform-changes MCP server.
 *   EventBridge (hourly) -> poller Lambda -> writes changes.db to S3
 *   Function URL (public) -> server Lambda -> reads changes.db from S3, logs every call to CloudWatch
 * Run ../build.sh first: it produces the build/ folder used as the Lambda code asset.
 */
export class PlatformChangesStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: PlatformChangesProps) {
    super(scope, id, props);
    const { domain, certificateArn, alertEmail } = props;

    // The data is rebuilt by the poller, so it is safe to delete with the stack.
    const bucket = new s3.Bucket(this, 'DataBucket', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });

    const code = lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'build'));
    const common = {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      code,
      environment: { CHANGES_S3_BUCKET: bucket.bucketName },
    };

    const pollerLogs = new logs.LogGroup(this, 'PollerLogs', {
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const poller = new lambda.Function(this, 'Poller', {
      ...common,
      handler: 'poller.handler',
      // An hourly run (poll + up to 40 model ratings, paced under 50 requests/minute) takes about 1-2 minutes.
      // The maximum leaves room for a manual backfill run: invoke with {"rate_limit": 550}.
      timeout: cdk.Duration.seconds(900),
      memorySize: 256,
      logGroup: pollerLogs,
    });
    bucket.grantReadWrite(poller);

    // Importance rating with Claude Haiku 4.5 through the EU geographic inference profile. The profile routes each
    // request to one of these EU Regions, so the role needs the profile plus the model in each of them.
    const BEDROCK_PROFILE = 'eu.anthropic.claude-haiku-4-5-20251001-v1:0';
    const BEDROCK_MODEL_REGIONS = ['eu-north-1', 'eu-west-1', 'eu-west-3', 'eu-south-1', 'eu-south-2', 'eu-central-1'];
    poller.addEnvironment('BEDROCK_MODEL', BEDROCK_PROFILE);
    poller.addEnvironment('RATE_LIMIT', '40');
    poller.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock:InvokeModel'],
      resources: [
        `arn:aws:bedrock:${this.region}:${this.account}:inference-profile/${BEDROCK_PROFILE}`,
        ...BEDROCK_MODEL_REGIONS.map(r => `arn:aws:bedrock:${r}::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0`),
      ],
    }));
    new events.Rule(this, 'HourlyPoll', {
      schedule: events.Schedule.rate(cdk.Duration.hours(1)),
      targets: [new targets.LambdaFunction(poller)],
    });

    const serverLogs = new logs.LogGroup(this, 'ServerLogs', {
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const server = new lambda.Function(this, 'Server', {
      ...common,
      handler: 'lambda_handler.handler',
      timeout: cdk.Duration.seconds(15),
      memorySize: 512,
      // Caps cost and abuse on the public endpoint: at most 10 simultaneous executions.
      reservedConcurrentExecutions: 10,
      logGroup: serverLogs,
    });
    bucket.grantRead(server);

    const url = server.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.NONE });

    // ---- Landing page: private bucket -> CloudFront (origin access control, so the bucket is never public).
    // The hourly poller overwrites digest.json (the page's data) here; the page itself is deployed from ../../site.
    const siteBucket = new s3.Bucket(this, 'SiteBucket', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });
    const siteHeaders = new cloudfront.ResponseHeadersPolicy(this, 'SiteHeaders', {
      securityHeadersBehavior: {
        // Strict: the page is fully self-hosted (own CSS, JS, fonts) and only fetches its own digest.json.
        contentSecurityPolicy: {
          contentSecurityPolicy: "default-src 'none'; img-src 'self' data:; style-src 'self'; font-src 'self'; " +
            "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
          override: true,
        },
        strictTransportSecurity: { accessControlMaxAge: cdk.Duration.days(365), includeSubdomains: false, override: true },
        contentTypeOptions: { override: true },
        frameOptions: { frameOption: cloudfront.HeadersFrameOption.DENY, override: true },
        referrerPolicy: { referrerPolicy: cloudfront.HeadersReferrerPolicy.NO_REFERRER, override: true },
      },
    });
    const cdn = new cloudfront.Distribution(this, 'SiteCdn', {
      comment: 'platform-changes landing page',
      defaultRootObject: 'index.html',
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      domainNames: [domain],
      certificate: acm.Certificate.fromCertificateArn(this, 'SiteCert', certificateArn),
      minimumProtocolVersion: cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
      defaultBehavior: {
        origin: origins.S3BucketOrigin.withOriginAccessControl(siteBucket),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        responseHeadersPolicy: siteHeaders,
        compress: true,
      },
      additionalBehaviors: {
        // The MCP endpoint behind the same stable name. POST needs the all-methods group; never cache it; do not
        // forward the viewer Host header (a Function URL routes by its own host); HTTPS only (a redirect would break POST).
        '/mcp': {
          origin: new origins.FunctionUrlOrigin(url),
          allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
          cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
          originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
          viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
        },
      },
    });
    new s3deploy.BucketDeployment(this, 'DeploySite', {
      sources: [s3deploy.Source.asset(path.join(__dirname, '..', '..', 'site'), {
        // digest.json is only a sample: the poller writes the real one hourly, and a deploy must not put the old one back.
        exclude: ['*.py', '__pycache__', 'digest.json'],
      })],
      destinationBucket: siteBucket,
      distribution: cdn,
      distributionPaths: ['/*'],
      prune: false, // keep the poller's digest.json
      cacheControl: [s3deploy.CacheControl.setPublic(), s3deploy.CacheControl.maxAge(cdk.Duration.minutes(5))],
    });
    poller.addEnvironment('SITE_BUCKET', siteBucket.bucketName);
    siteBucket.grantPut(poller);
    new cdk.CfnOutput(this, 'SiteUrl', { value: `https://${cdn.distributionDomainName}` });
    new cdk.CfnOutput(this, 'PublicUrl', { value: `https://${domain}` });
    new cdk.CfnOutput(this, 'PublicMcpEndpoint', { value: `https://${domain}/mcp` });

    // ---- Outside-in canary: calls the PUBLIC endpoint every 15 minutes and checks the data is fresh.
    // If the URL were blocked or deleted, the other alarms could never fire (no invocations); this one does.
    // Uses ping and tools/list only; it never calls a tool.
    const canary = new lambda.Function(this, 'Canary', {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'index.handler',
      timeout: cdk.Duration.seconds(30),
      memorySize: 128,
      environment: { MCP_URL: `https://${domain}/mcp`, RAW_URL: `${url.url}mcp`, BUCKET: bucket.bucketName },
      code: lambda.Code.fromInline([
        'import datetime, json, os, urllib.request',
        'import boto3',
        '',
        'def rpc(url, method, id_):',
        '    body = json.dumps({"jsonrpc": "2.0", "id": id_, "method": method}).encode()',
        '    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})',
        '    with urllib.request.urlopen(req, timeout=15) as r:',
        '        return json.loads(r.read())',
        '',
        '# Public name first (tests DNS, the certificate and CloudFront), then the raw Function URL.',
        '# If only the public check fails, the problem is in front of the function, not in it.',
        'def check(name, url):',
        '    assert rpc(url, "ping", 1).get("result") == {}, f"{name}: ping failed"',
        '    tools = rpc(url, "tools/list", 2)["result"]["tools"]',
        '    assert len(tools) >= 5, f"{name}: only {len(tools)} tools listed"',
        '    return len(tools)',
        '',
        'def handler(event, context):',
        '    tools = {name: check(name, os.environ[var]) for name, var in (("public", "MCP_URL"), ("raw", "RAW_URL"))}',
        '    head = boto3.client("s3").head_object(Bucket=os.environ["BUCKET"], Key="changes.db")',
        '    age = datetime.datetime.now(datetime.timezone.utc) - head["LastModified"]',
        '    assert age < datetime.timedelta(hours=3), f"data is {age} old"',
        '    print(json.dumps({"event": "canary", "ok": True, "tools": tools, "data_age_min": int(age.total_seconds() / 60)}))',
      ].join('\n')),
    });
    bucket.grantRead(canary);
    new events.Rule(this, 'CanarySchedule', {
      schedule: events.Schedule.rate(cdk.Duration.minutes(15)),
      targets: [new targets.LambdaFunction(canary)],
    });

    // ---- Alerts.
    // The recipient must click the confirmation email AWS sends, or no alerts are delivered.
    const alertTopic = new sns.Topic(this, 'Alerts');
    alertTopic.addSubscription(new subs.EmailSubscription(alertEmail));
    const notify = new cwActions.SnsAction(alertTopic);
    const alarm = (id: string, props: cloudwatch.AlarmProps) => {
      const a = new cloudwatch.Alarm(this, id, props);
      a.addAlarmAction(notify);
      a.addOkAction(notify);
      return a;
    };
    const hour = cdk.Duration.hours(1);
    const fiveMin = cdk.Duration.minutes(5);

    alarm('PollerErrors', {
      alarmDescription: 'The hourly feed poller crashed. The data will go stale.',
      metric: poller.metricErrors({ period: hour, statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    alarm('PollerStopped', {
      alarmDescription: 'The poller has not run for 3 hours (schedule broken or function disabled).',
      metric: poller.metricInvocations({ period: hour, statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 3, datapointsToAlarm: 3,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    // The poller logs {"event":"poll","failed":N}. This turns N into a metric.
    new logs.MetricFilter(this, 'FailedSourcesFilter', {
      logGroup: pollerLogs,
      metricNamespace: 'PlatformChanges',
      metricName: 'FailedSources',
      filterPattern: logs.FilterPattern.stringValue('$.event', '=', 'poll'),
      metricValue: '$.failed',
    });
    alarm('FeedsFailing', {
      alarmDescription: '3 or more of the 14 sources (feeds and policy pages) failed on two polls in a row.',
      metric: new cloudwatch.Metric({ namespace: 'PlatformChanges', metricName: 'FailedSources', period: hour, statistic: 'Maximum' }),
      threshold: 3, evaluationPeriods: 2, datapointsToAlarm: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    // One source failing for a long time must not hide behind "7 of 8 feeds are fine". The poller tracks a
    // per-source consecutive-failure streak (fetch errors, HTTP errors, or a feed that parses to zero entries).
    new logs.MetricFilter(this, 'FailStreakFilter', {
      logGroup: pollerLogs,
      metricNamespace: 'PlatformChanges',
      metricName: 'MaxSourceFailStreak',
      filterPattern: logs.FilterPattern.stringValue('$.event', '=', 'poll'),
      metricValue: '$.max_fail_streak',
    });
    alarm('SourceStale', {
      alarmDescription: 'One source has failed to fetch, or returned an empty feed, 6 polls in a row (about 6 hours). ' +
        'The poll log event lists the stale sources.',
      metric: new cloudwatch.Metric({ namespace: 'PlatformChanges', metricName: 'MaxSourceFailStreak', period: hour, statistic: 'Maximum' }),
      threshold: 6, evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    // The poller logs {"event":"rate","failed":N} after model rating. Failures fall back to the heuristic, so this is
    // a quality alarm, not an outage: access revoked, quota cut, or Bedrock down for hours.
    new logs.MetricFilter(this, 'RatingFailuresFilter', {
      logGroup: pollerLogs,
      metricNamespace: 'PlatformChanges',
      metricName: 'RatingFailures',
      filterPattern: logs.FilterPattern.stringValue('$.event', '=', 'rate'),
      metricValue: '$.failed',
    });
    alarm('RatingFailing', {
      alarmDescription: 'AI importance rating failed on 3 hourly runs in a row. Items fall back to the keyword heuristic. ' +
        'The rate log event has last_error and last_bad_answer.',
      metric: new cloudwatch.Metric({ namespace: 'PlatformChanges', metricName: 'RatingFailures', period: hour, statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 3, datapointsToAlarm: 3,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    alarm('ServerErrors', {
      alarmDescription: 'The public MCP endpoint is crashing on requests.',
      metric: server.metricErrors({ period: fiveMin, statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    alarm('ServerThrottled', {
      alarmDescription: 'The 10-execution cap was hit: either real demand or abuse. Worth a look either way.',
      metric: server.metricThrottles({ period: fiveMin, statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    alarm('CanaryFailing', {
      alarmDescription: 'The outside-in check failed twice in a row: endpoint unreachable, broken, or data older than 3 hours.',
      metric: canary.metricErrors({ period: cdk.Duration.minutes(15), statistic: 'Sum' }),
      threshold: 1, evaluationPeriods: 2, datapointsToAlarm: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    cdk.Tags.of(this).add('project', 'platform-changes-mcp');
    new cdk.CfnOutput(this, 'McpEndpoint', { value: `${url.url}mcp` });
    new cdk.CfnOutput(this, 'PollerFunctionName', { value: poller.functionName });
    new cdk.CfnOutput(this, 'ServerLogGroup', { value: serverLogs.logGroupName });
  }
}
