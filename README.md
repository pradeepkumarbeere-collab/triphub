# TripHub: AWS travel booking platform

Flask app on EC2 (gunicorn + nginx), bookings in DynamoDB, email alerts via SNS, access via an IAM instance role.

## 1. Provision data layer (admin machine, AWS CLI configured)
    pip install boto3 tzdata
    python setup_aws.py --region ap-south-1 --prefix tb      # prints SNS_TOPIC_ARN

## 2. IAM role for EC2 (no access keys anywhere)
Edit `iam/ec2-policy.json` (replace REGION and ACCOUNT_ID), then:

    aws iam create-role --role-name triphub-ec2 --assume-role-policy-document file://iam/ec2-trust.json
    aws iam put-role-policy --role-name triphub-ec2 --policy-name triphub --policy-document file://iam/ec2-policy.json
    aws iam create-instance-profile --instance-profile-name triphub-ec2
    aws iam add-role-to-instance-profile --instance-profile-name triphub-ec2 --role-name triphub-ec2

## 3. Launch EC2 and deploy
Amazon Linux 2023, instance profile `triphub-ec2`, security group allowing inbound 80 (and 443 if you add TLS) and SSH only from your IP. Copy this folder to the instance, then:

    SNS_TOPIC_ARN=<arn from step 1> AWS_REGION=ap-south-1 bash deploy/ec2_setup.sh

## Notes
- Each user is subscribed to the topic with a filter policy on `user_id`, so alerts only reach that user. AWS sends a confirmation email on registration; alerts are delivered only after the user clicks Confirm.
- Use HTTPS in production (ALB + ACM), then add `COOKIE_SECURE=1` to `/etc/triphub.env` and restart.
- Seats are decremented/restored in DynamoDB transactions, so overselling and double-cancel restocking can't happen.
