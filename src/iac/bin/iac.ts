import { App } from 'aws-cdk-lib';
import { CrawlioExampleStack } from '../lib/CrawlioExampleStack';

new CrawlioExampleStack(new App(), 'CrawlioExample', { description: 'crawlio example deployment with synthetic names' });
